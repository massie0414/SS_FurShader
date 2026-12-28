/*
** セガサターン ファーシェーダーサンプル: 入力、カメラ、地面、表示
*/
#include <jo/jo.h>
#include "fur.h"

#define FLOOR_SIZE          (256)       // 地面の画像の大きさ (画素)
#define FLOOR_TILE          (32)
#define FLOOR_SCALE         (4)         // 地面の 1 画素の大きさ
#define FLOOR_REPEAT        (FLOOR_SIZE * FLOOR_SCALE)
#define SHADOW_SIDES        (6)         // 影は (SHADOW_SIDES - 1) 枚の四角形で描く楕円
#define SHADOW_DEPTH        (20000)     // 影をいつも一番奥に描くための深さ
#define CAMERA_ANGLE        (45)        // 画角 (度)
#define TARGET_Y            (-150)      // カメラが見る高さ (上がマイナス)
#define DEMO_FRAMES         (30 * 6)    // 操作するまで、この間隔で動きを切り替える
#define FIXED_DEGREE        (JO_FIXED_PI / 180)

static const struct
{
    const char              *name;
    int                     speed;      // 1 フレームに地面が動く量
    int                     stream;     // 向かい風
}                           clip_info[CLIP_COUNT] = {{"SURVEY", 0, 0}, {"WALK", 13, 60}, {"RUN", 26, 200}};

static fur_params           params = {CLIP_SURVEY, 0, FUR_LAYERS, FUR_UNIT, FUR_UNIT, 0};
static bool                 wind_enabled = true;
static bool                 fur_enabled = true;
static bool                 spin_enabled = true;
static bool                 demo = true;
static int                  shells = FUR_LAYERS;
static int                  yaw = 40;
static int                  pitch = 12;
static int                  distance = 1200;
static int                  travel = 0;
static int                  frame_count = 0;
static jo_camera            camera;
static jo_3d_mesh           *shadow;
static jo_palette           floor_palette;
static unsigned char        floor_pixels[FLOOR_SIZE * FLOOR_SIZE];

/*
** 入力
*/

static bool                 pressed(const jo_gamepad_keys key)
{
    if (!jo_is_pad1_key_down(key))
        return (false);
    demo = false;
    return (true);
}

static void                 read_pad(void)
{
    if (!jo_is_pad1_available())
        return;
    if (pressed(JO_KEY_A))
    {
        params.clip = (params.clip + 1) % CLIP_COUNT;
        JO_ZERO(params.time);
    }
    if (pressed(JO_KEY_B))
        wind_enabled = !wind_enabled;
    if (pressed(JO_KEY_C))
        fur_enabled = !fur_enabled;
    if (pressed(JO_KEY_X))
        shells = JO_MAX(shells - 1, 0);
    if (pressed(JO_KEY_Z))
        shells = JO_MIN(shells + 1, FUR_LAYERS);
    if (pressed(JO_KEY_Y))                              // 100 -> 125 -> 150 -> 50 -> 75 %
        params.length = params.length >= FUR_UNIT * 3 / 2 ? FUR_UNIT / 2 : params.length + FUR_UNIT / 4;
    if (pressed(JO_KEY_START))
        spin_enabled = !spin_enabled;
    if (jo_is_pad1_key_pressed(JO_KEY_LEFT))
        yaw += 3;
    if (jo_is_pad1_key_pressed(JO_KEY_RIGHT))
        yaw -= 3;
    if (jo_is_pad1_key_pressed(JO_KEY_LEFT) || jo_is_pad1_key_pressed(JO_KEY_RIGHT))
        spin_enabled = false;
    if (jo_is_pad1_key_pressed(JO_KEY_UP))
        pitch = JO_MIN(pitch + 1, 50);
    if (jo_is_pad1_key_pressed(JO_KEY_DOWN))
        pitch = JO_MAX(pitch - 1, 4);
    if (jo_is_pad1_key_pressed(JO_KEY_L))
        distance = JO_MIN(distance + 16, 1600);
    if (jo_is_pad1_key_pressed(JO_KEY_R))
        distance = JO_MAX(distance - 16, 640);
}

/** a を b へなめらかに近づける */
static int                  approach(const int a, const int b, const int step)
{
    return (a < b ? JO_MIN(a + step, b) : JO_MAX(a - step, b));
}

static void                 update(void)
{
    ++frame_count;
    read_pad();
    if (demo && frame_count % DEMO_FRAMES == 0)
    {
        params.clip = (params.clip + 1) % CLIP_COUNT;
        JO_ZERO(params.time);
    }
    if (spin_enabled)
        ++yaw;
    yaw = (yaw + 540) % 360 - 180;
    params.time += JO_FRAMERATE;
    params.shells = fur_enabled ? shells : 0;
    params.wind = approach(params.wind, wind_enabled ? FUR_UNIT : 0, 8);
    params.stream = approach(params.stream, clip_info[params.clip].stream, 8);
    travel = (travel + clip_info[params.clip].speed) % FLOOR_REPEAT;
}

/*
** 背景 (VDP2)
*/

/** 市松模様の芝生。RBG0 を遠近のある地面として使う */
static void                 create_floor(void)
{
    jo_img_8bits            image = {FLOOR_SIZE, FLOOR_SIZE, floor_pixels};
    int                     x;
    int                     y;
    int                     i;

    jo_create_palette(&floor_palette);
    for (JO_ZERO(i); i < 8; ++i)
    {
        floor_palette.data[i] = JO_COLOR_RGB(84 + i * 5, 128 + i * 5, 72 + i * 4);
        floor_palette.data[8 + i] = JO_COLOR_RGB(108 + i * 5, 150 + i * 5, 90 + i * 4);
    }
    for (JO_ZERO(y); y < FLOOR_SIZE; ++y)
        for (JO_ZERO(x); x < FLOOR_SIZE; ++x)
            floor_pixels[y * FLOOR_SIZE + x] = (unsigned char)(jo_random(8) + ((x / FLOOR_TILE + y / FLOOR_TILE) & 1) * 8);
    jo_vdp2_enable_rbg0();
    jo_vdp2_set_rbg0_plane_a_8bits_image(&image, floor_palette.id, true, false);
    jo_vdp2_set_rbg0_far_limit(10);
    jo_vdp2_enable_shadow(JO_RBG0_SCREEN);
}

/** 走査線ごとの色で空のグラデーションを作る。地平線の高さに合わせて動かす */
static void                 draw_sky(void)
{
    static int              last_horizon = -10000;
    jo_color                colors[JO_TV_HEIGHT];
    int                     horizon;
    int                     t;
    int                     i;

    horizon = JO_TV_HEIGHT / 2 - jo_fixed2int(
                jo_fixed_mult(jo_3d_get_projection_distance(), jo_fixed_div(jo_fixed_sin(pitch * FIXED_DEGREE), jo_fixed_cos(pitch * FIXED_DEGREE))));
    if (horizon == last_horizon)
        return;
    last_horizon = horizon;
    for (JO_ZERO(i); i < JO_TV_HEIGHT; ++i)
    {
        t = JO_CLAMP(horizon + 24 - i, 0, 127);         // 0 = 地平線
        colors[i] = JO_COLOR_RGB(172 - t * 3 / 4, 200 - t / 2, 206 - t / 4);
    }
    jo_set_background_line_colors(colors);
}

static void                 draw_floor(void)
{
    jo_3d_push_matrix();
    {
        jo_3d_translate_matrix(0, 0, travel);           // キツネは -Z へ進むので、地面は +Z へ流れる
        jo_3d_rotate_matrix(90, 0, 0);
        jo_3d_set_scale(FLOOR_SCALE, FLOOR_SCALE, FLOOR_SCALE);
        jo_vdp2_draw_rbg0_plane_a(true);
    }
    jo_3d_pop_matrix();
}

/** 影の色のポリゴンを置くと、VDP2 がその下の地面を暗くする */
static void                 create_shadow(void)
{
    int                     i;
    int                     x;
    int                     z;

    shadow = jo_3d_create_indexed_mesh(SHADOW_SIDES * 2, SHADOW_SIDES - 1);
    for (JO_ZERO(i); i < SHADOW_SIDES; ++i)
    {
        x = jo_sin_mult(80, 12 + i * 156 / (SHADOW_SIDES - 1));
        z = -jo_cos_mult(290, 12 + i * 156 / (SHADOW_SIDES - 1)) + 20;
        jo_3d_set_mesh_vertice(shadow, jo_int2fixed(-x - 20), 0, jo_int2fixed(z), i * 2);
        jo_3d_set_mesh_vertice(shadow, jo_int2fixed(x - 20), 0, jo_int2fixed(z), i * 2 + 1);
    }
    for (JO_ZERO(i); i < SHADOW_SIDES - 1; ++i)
    {
        shadow->data.polygons[i].vertices[0] = i * 2;
        shadow->data.polygons[i].vertices[1] = i * 2 + 1;
        shadow->data.polygons[i].vertices[2] = i * 2 + 3;
        shadow->data.polygons[i].vertices[3] = i * 2 + 2;
        jo_3d_set_mesh_polygon_color(shadow, JO_VDP2_SHADOW_COLOR, i);
        shadow->data.attributes[i].plane = JO_3D_DUAL_PLANE;
    }
}

/*
** メインループ
*/

static void                 set_camera(void)
{
    jo_fixed                radius;

    radius = distance * jo_fixed_cos(pitch * FIXED_DEGREE);
    jo_3d_camera_set_target(&camera, 0, TARGET_Y, 0);
    camera.viewpoint[0] = jo_fixed_mult(radius, jo_fixed_sin(yaw * FIXED_DEGREE));
    camera.viewpoint[1] = jo_int2fixed(TARGET_Y) - distance * jo_fixed_sin(pitch * FIXED_DEGREE);
    camera.viewpoint[2] = -jo_fixed_mult(radius, jo_fixed_cos(yaw * FIXED_DEGREE));
    jo_3d_camera_look_at(&camera);
}

static void                 print_status(void)
{
    jo_printf(1, 1, "FUR SHADER SHELLS %d LENGTH %3d%% %2dFPS ", params.shells, params.length * 100 / FUR_UNIT, jo_core_get_fps());
    jo_printf(1, 2, "%-6s  WIND %-3s  COMMANDS %4d ", clip_info[params.clip].name, wind_enabled ? "ON" : "OFF", jo_vdp1_command_count());
    jo_printf(1, 25, "A:MOTION B:WIND C:FUR ON/OFF X/Z:SHELL");
    jo_printf(1, 26, "Y:LENGTH START:SPIN PAD:VIEW L/R:ZOOM");
}

static void                 game_loop(void)
{
    update();
    set_camera();
    draw_sky();
    draw_floor();
    jo_3d_set_depth_bias(SHADOW_DEPTH);
    jo_3d_mesh_draw(shadow);
    jo_3d_set_depth_bias(0);
    fur_update(&params);
    fur_draw(&params);
    print_status();
}

void                        jo_main(void)
{
    jo_core_init(JO_COLOR_RGB(172, 200, 206));
    jo_printf(14, 13, "NOW LOADING");
    if (!fur_init())
    {
        jo_core_error("FOX.BIN / FUR.BIN: load error");
        return;
    }
    jo_printf(14, 13, "           ");
    jo_3d_camera_init(&camera);
    jo_3d_perspective_angle(CAMERA_ANGLE);
    create_floor();
    create_shadow();
    jo_core_add_callback(game_loop);
    jo_core_run();
}
