/*
** ファーシェーダー (シェル法)
**
** サターンにはプログラマブルシェーダーがないので、仕事を次のように分ける。
**
**   頂点シェーダー    fur_update(): 根元から毛先まで、層ごとの頂点の位置を SH-2 が毎フレーム計算する
**   ピクセルシェーダー  tools/bake_fox.py: 「毛の断面の内側か」の判定を、四角形ごとのテクスチャに焼いておく
**   アルファテスト    VDP1 の透明画素 (色番号 0 は描かれない)
**   深度テスト      描く順番。奥の四角形から描き、同じくらいの深さなら内側の層から描く
**
** 高さ h (0 = 根元、1 = 毛先) の点は  位置 + a * h + b * h * h。a は立った毛、b は毛並みと風で寝るぶん。
*/
#include "fur.h"

#define MESH_COUNT          (FUR_LAYERS + 2)            // 地肌、毛の層、目
#define EYE_MESH            (FUR_LAYERS + 1)
#define MAX_POINTS          (512)

// 低速側のワーク RAM (1 MB) に、CD のファイルをそのまま置く
#define MODEL_FILE          ((char *)JO_WORK_RAM_LOW)
#define TEXTURE_FILE        ((char *)JO_WORK_RAM_LOW + 0x80000)

// 層が 1 つ外側になるごとに、この深さだけ手前にあることにして並べ替える。小さいと隣の四角形の地肌が毛を隠し、
// 大きいと奥の脚の毛が手前の脚より前に出る
#define LAYER_DEPTH         (10)

#define MASTER_SHELLS       (2)                         // マスター SH-2 が描く層の数。残りはスレーブ SH-2 が描く

#define WAVE_SIZE           (64)                        // 風の波を表す表の大きさ

/** ファイルの形式 (tools/bake_fox.py の main() が書く) */
typedef struct
{
    char                    magic[4];
    unsigned short          layers;
    unsigned short          clips;
    unsigned short          points;
    unsigned short          quads;
}                           fox_header;

typedef struct
{
    unsigned short          frames;
    unsigned short          duration;                   // 1/60 秒
}                           fox_clip;

typedef struct
{
    short                   pos[3];                     // 8.8 固定小数点
    short                   a[3];
    short                   b[3];
}                           fox_vertex;

typedef struct
{
    unsigned short          width;
    unsigned short          height;
    jo_color                lut[16];
    unsigned char           pixels[];
}                           fur_texture;

static jo_3d_mesh           *meshes[MESH_COUNT];
static const fox_vertex     *clip_vertices[CLIP_COUNT];
static fox_clip             clips[CLIP_COUNT];
static unsigned int         point_count;
static jo_fixed             point_bend[MAX_POINTS];     // 風で曲がる量 (毛の長さに比例)
static unsigned char        point_phase[MAX_POINTS];    // 風の波の位相
static jo_fixed             sine[WAVE_SIZE];
static int                  outer_shells;               // スレーブ SH-2 に渡す、描く層の数

/*
** 読み込み
*/

/** 四角形 1 枚・層 1 つごとに、専用のテクスチャを VDP1 の VRAM へ送る */
static const fur_texture    *load_layer(const int index, const unsigned short * const layer,
                                        const unsigned short (* const quads)[4], const fur_texture *texture)
{
    jo_3d_mesh              *mesh;
    unsigned int            i;
    int                     k;
    int                     sprite;

    mesh = jo_3d_create_indexed_mesh(layer[0], layer[1]);
    if (mesh == JO_NULL)
        return (JO_NULL);
    meshes[index] = mesh;
    for (JO_ZERO(i); i < layer[1]; ++i)
    {
        sprite = jo_sprite_add_4bits_lut(texture->pixels, texture->width, texture->height, texture->lut);
        if (sprite < 0)
            return (JO_NULL);
        for (JO_ZERO(k); k < 4; ++k)
            mesh->data.polygons[i].vertices[k] = quads[layer[2 + i]][k];
        jo_3d_set_mesh_polygon_texture(mesh, sprite, i);
        mesh->data.attributes[i].plane = JO_3D_SINGLE_PLANE;
        texture = (const fur_texture *)(texture->pixels + texture->width * texture->height / 2);
    }
    return (texture);
}

/** 風の計算で使う、点ごとの定数 */
static void                 init_wind(void)
{
    const fox_vertex        *v;
    unsigned int            i;
    int                     length;

    for (JO_ZERO(i); i < WAVE_SIZE; ++i)
        sine[i] = jo_fixed_sin(JO_FIXED_PI / (WAVE_SIZE / 2) * ((int)i < WAVE_SIZE / 2 ? (int)i : (int)i - WAVE_SIZE));
    v = clip_vertices[CLIP_SURVEY];
    for (JO_ZERO(i); i < point_count; ++i, ++v)
    {
        length = jo_sqrt(v->a[0] * v->a[0] + v->a[1] * v->a[1] + v->a[2] * v->a[2]);
        point_bend[i] = (length << 8) * FUR_WORLD_SCALE / (FUR_LAYERS * FUR_LAYERS);
        point_phase[i] = (unsigned char)((v->pos[0] + v->pos[2] / 2 + v->pos[1] / 4) >> 9);
    }
}

bool                        fur_init(void)
{
    const fox_header        *header;
    const fur_texture       *texture;
    const unsigned short    *data;
    const unsigned short    (*quads)[4];
    const fox_vertex        *vertices;
    int                     i;

    if (jo_fs_read_file_ptr("FOX.BIN", MODEL_FILE, JO_NULL) == JO_NULL ||
        jo_fs_read_file_ptr("FUR.BIN", TEXTURE_FILE, JO_NULL) == JO_NULL)
        return (false);
    header = (const fox_header *)MODEL_FILE;
    if (header->layers != FUR_LAYERS || header->clips != CLIP_COUNT || header->points > MAX_POINTS)
        return (false);
    point_count = header->points;
    data = (const unsigned short *)(header + 1);
    jo_memcpy(clips, data, sizeof(clips));
    data += sizeof(clips) / sizeof(*data);
    quads = (const unsigned short (*)[4])data;
    data += header->quads * 4;
    texture = (const fur_texture *)TEXTURE_FILE;
    for (JO_ZERO(i); i < MESH_COUNT; ++i)
    {
        if ((texture = load_layer(i, data, quads, texture)) == JO_NULL)
            return (false);
        data += 2 + data[1];
    }
    vertices = (const fox_vertex *)data;
    for (JO_ZERO(i); i < CLIP_COUNT; ++i)
    {
        clip_vertices[i] = vertices;
        vertices += clips[i].frames * point_count;
    }
    init_wind();
    return (true);
}

/*
** 頂点の計算
*/

/** 風の強さを、波の位相ごとに求めておく。結果は 1.0 = JO_FIXED_1 */
static void                 make_wind(const fur_params * const params, jo_fixed wind_x[WAVE_SIZE], jo_fixed wind_z[WAVE_SIZE])
{
    jo_fixed                gust;
    int                     i;

    for (JO_ZERO(i); i < WAVE_SIZE; ++i)
    {
        // 周期の違う 2 つの波を足して、そよぎを不規則に見せる
        gust = sine[JO_MOD_POW2(params->time / 2 - i, WAVE_SIZE)] + sine[JO_MOD_POW2(params->time * 5 / 4 - i * 2, WAVE_SIZE)] / 2;
        wind_x[i] = (JO_FIXED_1 * 5 / 10 + gust * 4 / 10) / FUR_UNIT * params->wind;
        wind_z[i] = (JO_FIXED_1 * 6 / 10 + gust * 3 / 10) / FUR_UNIT * params->stream;
    }
}

void                        fur_update(const fur_params * const params)
{
    jo_fixed                wind_x[WAVE_SIZE];
    jo_fixed                wind_z[WAVE_SIZE];
    jo_fixed                pos[3];
    jo_fixed                step[3];
    jo_fixed                bend[3];
    jo_pos3D_fixed          *out;
    const fox_clip          *clip;
    const fox_vertex        *v0;
    const fox_vertex        *v1;
    jo_fixed                scale_a;
    jo_fixed                scale_b;
    unsigned int            i;
    int                     time;
    int                     frame;
    int                     blend;
    int                     layer;
    int                     k;

    // 2 つのコマの間を補間する
    clip = &clips[params->clip];
    time = (int)(params->time % clip->duration) * clip->frames;
    frame = time / clip->duration;
    blend = (time - frame * clip->duration) * 256 / clip->duration;
    v0 = clip_vertices[params->clip] + frame * point_count;
    v1 = clip_vertices[params->clip] + (frame + 1 < clip->frames ? frame + 1 : 0) * point_count;

    make_wind(params, wind_x, wind_z);
    scale_a = JO_FIXED_1 / FUR_UNIT * params->length * FUR_WORLD_SCALE / FUR_LAYERS;
    scale_b = scale_a / FUR_LAYERS;
#define LERP(FIELD)         (((int)v0->FIELD << 8) + ((int)v1->FIELD - (int)v0->FIELD) * blend)

    for (JO_ZERO(i); i < point_count; ++i, ++v0, ++v1)
    {
        for (JO_ZERO(k); k < 3; ++k)
        {
            pos[k] = LERP(pos[k]) * FUR_WORLD_SCALE;
            step[k] = jo_fixed_mult(LERP(a[k]), scale_a);
            bend[k] = jo_fixed_mult(LERP(b[k]), scale_b);
        }
        k = JO_MOD_POW2(point_phase[i], WAVE_SIZE);
        time = point_bend[i] / FUR_UNIT * params->length;
        bend[0] += jo_fixed_mult(time, wind_x[k]);
        bend[2] += jo_fixed_mult(time, wind_z[k]);

        // a * h + b * h * h を足し算だけで求める (h が 1/FUR_LAYERS ずつ増えるので、階差をとる)
        for (JO_ZERO(k); k < 3; ++k)
        {
            step[k] += bend[k];
            bend[k] *= 2;
        }
        for (JO_ZERO(layer); layer <= FUR_LAYERS; ++layer)
        {
            if (i < meshes[layer]->data.point_count)
            {
                out = &meshes[layer]->data.points[i];
                out->x = pos[0];
                out->y = pos[1];
                out->z = pos[2];
            }
            for (JO_ZERO(k); k < 3; ++k)
            {
                pos[k] += step[k];
                step[k] += bend[k];
            }
        }
        if (i >= meshes[0]->data.point_count)           // 目には毛がないので、どの層でも位置は同じ
        {
            out = &meshes[EYE_MESH]->data.points[i];
            out->x = pos[0];
            out->y = pos[1];
            out->z = pos[2];
        }
    }
#undef LERP
}

/*
** 描画
*/

/** スレーブ SH-2 が外側の層を描く (マスター SH-2 と同時に動く) */
static void                 draw_outer_shells(void)
{
    int                     layer;

    for (layer = MASTER_SHELLS + 1; layer <= outer_shells; ++layer)
    {
        jo_3d_slave_set_depth_bias(-LAYER_DEPTH * layer);
        jo_3d_slave_mesh_draw(meshes[layer]);
    }
}

void                        fur_draw(const fur_params * const params)
{
    int                     layer;

    outer_shells = params->shells;
    jo_3d_slave_begin();
    jo_core_exec_on_slave(draw_outer_shells);

    jo_3d_mesh_draw(meshes[0]);
    jo_3d_set_depth_bias(-LAYER_DEPTH * (FUR_LAYERS + 1));
    jo_3d_mesh_draw(meshes[EYE_MESH]);
    for (layer = 1; layer <= JO_MIN(params->shells, MASTER_SHELLS); ++layer)
    {
        jo_3d_set_depth_bias(-LAYER_DEPTH * layer);
        jo_3d_mesh_draw(meshes[layer]);
    }
    jo_3d_set_depth_bias(0);

    // 描画命令は 1 フレーム約 1000 個まで。超えるときは、ここで外側の層から捨てられる
    jo_core_wait_for_slave();
    jo_3d_slave_end();
}
