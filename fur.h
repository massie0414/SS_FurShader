/*
** ファーシェーダー (シェル法)
**
** 同じメッシュを毛の向きに少しずつ膨らませ、毛の断面のテクスチャを貼って何層も重ねる。
*/
#ifndef FUR_H
# define FUR_H

# include <jo/jo.h>

# define FUR_LAYERS         (6)         // 毛の層の数。tools/bake_fox.py の LAYERS と一致させること
# define FUR_WORLD_SCALE    (4)         // モデルの 1 = 画面の世界の 4 (並べ替えに使う深さの精度を上げる)
# define FUR_UNIT           (256)       // 下の割合の 1.0

typedef enum
{
    CLIP_SURVEY,
    CLIP_WALK,
    CLIP_RUN,
    CLIP_COUNT
}                           fur_clip;

typedef struct
{
    fur_clip                clip;
    unsigned int            time;       // アニメーションの時刻 (1/60 秒)
    int                     shells;     // 描く層の数 (0 から FUR_LAYERS)
    int                     length;     // 毛の長さ (FUR_UNIT = 100 %)
    int                     wind;       // 横風の強さ (0 から FUR_UNIT)
    int                     stream;     // 走ったときの向かい風の強さ (0 から FUR_UNIT)
}                           fur_params;

/** @brief CD からモデルとテクスチャを読み込む
 *  @return false: 読み込みに失敗した */
bool                        fur_init(void);

/** @brief 毛の全部の層の頂点を計算する (GPU の頂点シェーダーにあたる) */
void                        fur_update(const fur_params * const params);

/** @brief 地肌、毛の層、目を描く */
void                        fur_draw(const fur_params * const params);

#endif /* !FUR_H */
