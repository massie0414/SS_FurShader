"""Fox.glb をセガサターン用のデータに変換する (PC 側で実行する)。

  cd/FOX.BIN     四角形メッシュ、毛の方向、頂点アニメーション
  cd/FUR.BIN     四角形ごと・層ごとのテクスチャ (16 色 + カラールックアップテーブル)

VDP1 には UV 座標がなく、「四角形 1 枚にテクスチャ 1 枚」を貼ることしかできない。
そこで、四角形ごとに専用のテクスチャを作り、「この点は毛の断面の内側か」という
ピクセルシェーダーの計算をここで済ませておく。

使い方: python tools/bake_fox.py [--preview]      (Pillow が必要)
"""
import argparse
import io
import json
import math
import struct
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent

LAYERS = 6           # 毛の層の数。fur.h の FUR_LAYERS と一致させること
DENSITY = 0.50       # 長さ 1 あたりの毛の数 (キツネの全長は約 155)
TEXELS = 1.30        # 長さ 1 あたりのテクセル数
LONG_FUR = 4.0       # これより長い毛は全部の層を描く。短い毛は 1 層おきにして負荷を減らす
MAX_TEXTURE = 32
MIN_TEXELS = 3       # 毛がこれより少ないテクスチャは捨て、描画命令を節約する
LIGHT = (0.35, 0.80, 0.48)  # 光の向き (キツネは回らずカメラが回るので、明るさも焼き込める)
CLIPS = (("Survey", 27), ("Walk", 16), ("Run", 20))  # (名前, コマ数)
EYE_UVS = ((556 / 1024, 515 / 1024), (102 / 1024, 808 / 1024))
EYE_SIZE = 2.3       # 目の半径

# (ボーン名の先頭, 毛の長さ, 毛並みの向き)。上から順に照合する。頭が +Z、尾が -Z
STYLES = (
    ("b_Tail01", 7.5, (0.0, -0.2, -1.2)),
    ("b_Tail", 11.0, (0.0, -0.1, -1.2)),
    ("b_Head", 2.4, (0.0, 0.1, -1.5)),
    ("b_Neck", 6.4, (0.0, -0.5, -1.2)),
    ("b_RightUpperArm", 4.3, (0.0, -1.1, -0.6)),
    ("b_LeftUpperArm", 4.3, (0.0, -1.1, -0.6)),
    ("b_RightLeg01", 5.0, (0.0, -0.9, -0.9)),
    ("b_LeftLeg01", 5.0, (0.0, -0.9, -0.9)),
    ("b_RightLeg02", 2.8, (0.0, -1.2, -0.5)),
    ("b_LeftLeg02", 2.8, (0.0, -1.2, -0.5)),
    ("b_RightHand", 0.0, (0.0, -1.0, -0.2)),
    ("b_LeftHand", 0.0, (0.0, -1.0, -0.2)),
    ("b_RightF", 0.0, (0.0, -1.2, -0.2)),  # ForeArm, Foot
    ("b_LeftF", 0.0, (0.0, -1.2, -0.2)),
    ("", 6.0, (0.0, -0.4, -1.3)),          # 胴体
)


# ---------------------------------------------------------------- 小さな数学

def add(a, b): return tuple(x + y for x, y in zip(a, b))
def sub(a, b): return tuple(x - y for x, y in zip(a, b))
def mul(a, s): return tuple(x * s for x in a)
def dot(a, b): return sum(x * y for x, y in zip(a, b))
def clamp(x, lo=0.0, hi=1.0): return lo if x < lo else hi if x > hi else x
def lerp(a, b, t): return a + (b - a) * t
def mix(points, weights): return tuple(sum(p[k] * w for p, w in zip(points, weights)) for k in range(len(points[0])))


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def normalize(a):
    length = math.sqrt(dot(a, a))
    return mul(a, 1.0 / length) if length > 1e-9 else (0.0,) * (len(a) - 1) + (1.0,)


def smoothstep(a, b, x):
    t = clamp((x - a) / (b - a))
    return t * t * (3.0 - 2.0 * t)


# ---------------------------------------------------------------- GLB

class Glb:
    def __init__(self, path):
        data = path.read_bytes()
        size = struct.unpack_from("<I", data, 12)[0]
        self.json = json.loads(data[20:20 + size])
        self.data = data[20 + size + 8:]

    def view(self, index):
        view = self.json["bufferViews"][index]
        start = view.get("byteOffset", 0)
        return self.data[start:start + view["byteLength"]]

    def accessor(self, index):
        a = self.json["accessors"][index]
        count = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}[a["type"]]
        code = {5126: "f", 5123: "H", 5121: "B"}[a["componentType"]]
        fmt = "<%d%s" % (count, code)
        view = self.view(a["bufferView"])
        stride = self.json["bufferViews"][a["bufferView"]].get("byteStride", struct.calcsize(fmt))
        return [struct.unpack_from(fmt, view, a.get("byteOffset", 0) + i * stride)
                for i in range(a["count"])]


# ---------------------------------------------------------------- メッシュ

class Point:
    """位置が同じ頂点をまとめたもの。UV は三角形の側に持たせる。"""
    __slots__ = ("pos", "normal", "comb", "length", "weights", "index")


def load_mesh(glb, bone_names):
    """points と、(3 つの Point, 3 つの UV) の三角形のリストを返す。"""
    attributes = glb.json["meshes"][0]["primitives"][0]["attributes"]
    columns = [glb.accessor(attributes[k])
               for k in ("POSITION", "TEXCOORD_0", "JOINTS_0", "WEIGHTS_0")]
    points, corners = {}, []
    for pos, uv, joints, weights in zip(*columns):
        key = tuple(round(x, 3) for x in pos)
        p = points.get(key)
        if p is None:
            p = points[key] = Point()
            p.pos, p.normal, p.comb, p.length, p.weights = pos, (0.0,) * 3, (0.0,) * 3, 0.0, {}
            for joint, weight in zip(joints, weights):
                if weight <= 0.0:
                    continue
                p.weights[joint] = p.weights.get(joint, 0.0) + weight
                _, length, comb = next(s for s in STYLES if bone_names[joint].startswith(s[0]))
                p.length += length * weight
                p.comb = add(p.comb, mul(comb, weight))
            p.length *= clamp((66.0 - pos[2]) / 5.0)  # 鼻先には生やさない
        corners.append((p, uv))
    triangles = []
    for i in range(0, len(corners), 3):
        ps, uvs = zip(*corners[i:i + 3])
        if len(set(map(id, ps))) < 3:
            continue
        face = cross(sub(ps[1].pos, ps[0].pos), sub(ps[2].pos, ps[0].pos))
        for p in ps:
            p.normal = add(p.normal, face)
        triangles.append((ps, uvs))
    for p in points.values():
        p.normal = normalize(p.normal)
    return list(points.values()), triangles


def make_quads(triangles):
    """隣り合う三角形を 2 枚ずつ組にする。VDP1 の描画命令は 1 フレーム約 1000 個までなので、
    四角形にして命令の数を半分にする。返り値は (4 つの Point, 元の三角形のリスト)。"""
    edges = {}
    for i, (ps, _) in enumerate(triangles):
        for k in range(3):
            edges.setdefault((id(ps[k]), id(ps[(k + 1) % 3])), (i, k))

    def face_normal(a, b, c):
        return cross(sub(b.pos, a.pos), sub(c.pos, a.pos))

    candidates = []
    for i, (ps, _) in enumerate(triangles):
        for k in range(3):
            other = edges.get((id(ps[(k + 1) % 3]), id(ps[k])))
            if other is None or other[0] <= i:
                continue
            j, m = other
            c, a, b = ps[k], ps[(k + 1) % 3], ps[(k + 2) % 3]
            d = triangles[j][0][(m + 2) % 3]
            if d in (a, b, c):
                continue
            n1, n2 = normalize(face_normal(a, b, c)), normalize(face_normal(a, c, d))
            quad, n = (a, b, c, d), normalize(add(n1, n2))
            skew, convex = 0.0, True
            for q in range(4):
                e1 = normalize(sub(quad[(q + 1) % 4].pos, quad[q].pos))
                e2 = normalize(sub(quad[(q + 3) % 4].pos, quad[q].pos))
                convex &= dot(cross(e1, e2), n) > 0.08
                skew = max(skew, abs(dot(e1, e2)))
            if convex and dot(n1, n2) > 0.25:
                candidates.append(((1.0 - dot(n1, n2)) * 2.0 + skew, i, j, quad))

    # 組にできる相手が少ない三角形を優先し、余りを減らす
    pairs, used = [], set()
    while True:
        degree = {}
        candidates = [c for c in candidates if c[1] not in used and c[2] not in used]
        if not candidates:
            break
        for _, i, j, _ in candidates:
            degree[i] = degree.get(i, 0) + 1
            degree[j] = degree.get(j, 0) + 1
        _, i, j, quad = min(candidates, key=lambda c: (min(degree[c[1]], degree[c[2]]) > 1, c[0]))
        used |= {i, j}
        pairs.append((quad, [triangles[i], triangles[j]]))
    for i, triangle in enumerate(triangles):
        if i not in used:
            pairs.append(((*triangle[0], triangle[0][2]), [triangle]))
    print(f"mesh: {len(triangles)} triangles -> {len(pairs)} quads "
          f"({len(triangles) - len(used)} single triangles)")
    return pairs


def barycentric3(ps, p):
    """p を三角形の平面へ投影した点の重心座標。"""
    a, b, c = ps
    e1, e2, d = sub(b, a), sub(c, a), sub(p, a)
    d11, d12, d22, p1, p2 = dot(e1, e1), dot(e1, e2), dot(e2, e2), dot(d, e1), dot(d, e2)
    area = d11 * d22 - d12 * d12
    if area < 1e-9:
        return None
    s, t = (d22 * p1 - d12 * p2) / area, (d11 * p2 - d12 * p1) / area
    return 1.0 - s - t, s, t


def barycentric2(uvs, u, v):
    return barycentric3([(*c, 0.0) for c in uvs], (u, v, 0.0))


def find_eyes(triangles):
    """元のモデルには目がないので、顔の上の位置を UV で指定して付け足す。"""
    eyes = []
    for uv in EYE_UVS:
        for ps, uvs in triangles:
            bary = barycentric2(uvs, *uv)
            if bary and min(bary) >= 0.0:
                weights = {}
                for p, b in zip(ps, bary):
                    for joint, weight in p.weights.items():
                        weights[joint] = weights.get(joint, 0.0) + weight * b
                eyes.append((mix([p.pos for p in ps], bary),
                             normalize(mix([p.normal for p in ps], bary)), weights))
                break
    assert len(eyes) == 2
    return eyes


def make_eye(eye):
    pos, normal, weights = eye
    center = add(pos, mul(normal, 0.8))
    right = normalize(cross((0.0, 1.0, 0.0), normal))
    up = cross(normal, right)
    points = []
    for x, y in ((-1, 1), (1, 1), (1, -1), (-1, -1)):  # 左上から時計回り
        p = Point()
        p.pos = add(center, add(mul(right, x * EYE_SIZE), mul(up, y * EYE_SIZE)))
        p.normal, p.comb, p.length, p.weights = normal, (0.0,) * 3, 0.0, weights
        points.append(p)
    return tuple(points)


# ---------------------------------------------------------------- 骨とアニメーション

def quat_matrix(q, t):
    x, y, z, w = q
    return ((1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w), t[0]),
            (2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w), t[1]),
            (2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y), t[2]))


def matmul(a, b):
    return tuple(tuple(sum(a[r][k] * b[k][c] for k in range(3)) + (a[r][3] if c == 3 else 0.0)
                       for c in range(4)) for r in range(3))


class Skeleton:
    def __init__(self, glb):
        self.glb, self.nodes = glb, glb.json["nodes"]
        self.parents = {c: i for i, n in enumerate(self.nodes) for c in n.get("children", ())}
        self.joints = glb.json["skins"][0]["joints"]
        self.inverse = [tuple(tuple(m[c * 4 + r] for c in range(4)) for r in range(3))
                        for m in glb.accessor(glb.json["skins"][0]["inverseBindMatrices"])]

    def pose(self, name, count):
        """count コマぶんの、関節ごとのスキニング行列。"""
        animation = next(a for a in self.glb.json["animations"] if a["name"] == name)
        channels = {}
        for channel in animation["channels"]:
            sampler = animation["samplers"][channel["sampler"]]
            channels[channel["target"]["node"], channel["target"]["path"]] = (
                [t[0] for t in self.glb.accessor(sampler["input"])], self.glb.accessor(sampler["output"]))
        end = max(times[-1] for times, _ in channels.values())

        def sample(node, path, default, time):
            if (node, path) not in channels:
                return tuple(self.nodes[node].get(path, default))
            times, values = channels[node, path]
            for i in range(1, len(times)):
                if time <= times[i]:
                    a, b = values[i - 1], values[i]
                    if path == "rotation" and dot(a, b) < 0.0:
                        b = mul(b, -1.0)
                    t = clamp((time - times[i - 1]) / (times[i] - times[i - 1]))
                    value = add(a, mul(sub(b, a), t))
                    return normalize(value) if path == "rotation" else value
            return values[-1]

        frames = []
        for frame in range(count):  # 最後のコマは最初のコマと同じなので含めない
            time, cache = end * frame / count, {}

            def world(node):
                if node not in cache:
                    local = quat_matrix(sample(node, "rotation", (0, 0, 0, 1), time),
                                        sample(node, "translation", (0, 0, 0), time))
                    parent = self.parents.get(node)
                    cache[node] = local if parent is None else matmul(world(parent), local)
                return cache[node]

            frames.append([matmul(world(j), inv) for j, inv in zip(self.joints, self.inverse)])
        return end, frames


def skin(point, matrices):
    """位置と、毛の形を表す 2 つのベクトル a, b を求める。

    高さ h (0 = 根元、1 = 毛先) の点は  位置 + a * h + b * h * h  になる。
    a は法線の向きに立った毛、b は毛並みと重力で寝たぶん。
    """
    total = sum(point.weights.values())
    m = [[sum(matrices[j][r][c] * w for j, w in point.weights.items()) / total for c in range(4)]
         for r in range(3)]
    pos = tuple(dot(row[:3], point.pos) + row[3] for row in m)
    normal = normalize(tuple(dot(row[:3], point.normal) for row in m))
    force = add(tuple(dot(row[:3], point.comb) for row in m), (0.0, -0.35, 0.0))
    push = dot(force, normal)  # 毛が体の内側へ折れ込まないように制限する
    force = add(sub(force, mul(normal, push)), mul(normal, clamp(push, -0.3, 0.3)))
    a = mul(normal, point.length)
    tip = mul(normalize(add(normal, force)), point.length)
    return pos, a, sub(tip, a)


# ---------------------------------------------------------------- 毛の焼き込み

def hash3(x, y, z):
    """PCG3D ハッシュ: 整数座標から 0..1 の乱数を 3 つ作る。"""
    m = 0xffffffff
    x, y, z = ((c * 1664525 + 1013904223) & m for c in (x, y, z))
    for shift in (16, 0):
        x = (x + y * z) & m
        y = (y + z * x) & m
        z = (z + x * y) & m
        if shift:
            x, y, z = x ^ (x >> 16), y ^ (y >> 16), z ^ (z >> 16)
    return (x & 0xffff) / 65535.0, (y & 0xffff) / 65535.0, (z & 0xffff) / 65535.0


hash_cache = {}


def cell_random(x, y, z):
    key = (x, y, z)
    value = hash_cache.get(key)
    if value is None:
        value = hash_cache[key] = hash3(x, y, z)
    return value


def find_hair(p):
    """モデル空間に立体的な格子を置き、一番近い毛を探す。

    UV を使わずに毛の位置を決めるので、四角形の継ぎ目でも毛がつながる。
    """
    x, y, z = (c * DENSITY for c in p)
    # 平らな面と格子が平行になると縞が出るので、半端な角度に傾けておく
    x, y, z = (0.4536 * x - 0.6816 * y + 0.5741 * z + 1024.0,
               0.8912 * x + 0.3469 * y - 0.2922 * z + 1024.0,
               0.6442 * y + 0.7648 * z + 1024.0)
    best, best_random = 1e9, None
    for i in (0, 1):  # 半マスずらした 2 つの格子を重ねる (体心立方格子)
        qx, qy, qz = x + 0.5 * i, y + 0.5 * i, z + 0.5 * i
        cx, cy, cz = int(qx), int(qy), int(qz)
        random = cell_random(cx + i * 7919, cy, cz)
        d = sum((q - c - 0.5 - (r - 0.5) * 0.45) ** 2
                for q, c, r in zip((qx, qy, qz), (cx, cy, cz), random))
        if d < best:
            best, best_random = d, random
    return math.sqrt(best), best_random


def texture_size(ps):
    a, b, c, d = (p.pos for p in ps)
    width = max(math.dist(a, b), math.dist(d, c)) * TEXELS
    height = max(math.dist(a, d), math.dist(b, c)) * TEXELS
    # VDP1 のテクスチャの幅は 8 の倍数だけ
    w = int(clamp(math.floor(width / 8.0 + 0.6) * 8, 8, MAX_TEXTURE))
    h = int(clamp(round(height / 4.0) * 4, 8, MAX_TEXTURE))
    return w, h, abs(w - width) + abs(h - height)


def orient(ps):
    """左上から時計回り (画面上) に並べ、テクスチャの幅が 8 の倍数に近くなる向きを選ぶ。"""
    a, b, c, d = ps
    if c is d:
        return min(((x, z, y, y) for x, y, z in ((a, b, c), (b, c, a), (c, a, b))),
                   key=lambda q: texture_size(q)[2])
    return min(((a, d, c, b), (b, a, d, c)), key=lambda q: texture_size(q)[2])


def bake_quad(ps, triangles, layers, eyes, source):
    """1 枚の四角形について、地肌と各層のテクセルを (R, G, B) か None のリストで返す。"""
    w, h, _ = texture_size(ps)
    corners, size = [p.pos for p in ps], source.size[0]
    pixels = source.load()
    textures = {layer: [] for layer in (0, *layers)}
    for y in range(h):
        for x in range(w):
            u, v = (x + 0.5) / w, (y + 0.5) / h
            p = mix(corners, ((1 - u) * (1 - v), u * (1 - v), u * v, (1 - u) * v))
            best = None
            for tps, uvs in triangles:
                bary = barycentric3([t.pos for t in tps], p)
                if bary and (best is None or min(bary) > min(best[0])):
                    best = bary, tps, uvs
            bary, tps, uvs = best
            bary = [max(0.0, b) for b in bary]
            bary = [b / sum(bary) for b in bary]
            p = mix([t.pos for t in tps], bary)
            fur = sum(t.length * b for t, b in zip(tps, bary))
            normal = normalize(mix([t.normal for t in tps], bary))
            uv = mix(uvs, bary)
            color = pixels[int(uv[0] * size) % size, int(uv[1] * size) % size]

            wrap = clamp(dot(normal, normalize(LIGHT)) * 0.6 + 0.4)
            light = 0.50 + 0.72 * wrap
            distance, random = find_hair(p)
            covered = smoothstep(0.0, 0.6, fur)  # 0 = 毛のない部分 (鼻、足先)
            shade = lerp(1.0, lerp(0.80, 1.14, random[1]), covered)
            length = lerp(0.70, 1.15, random[2]) * covered
            for eye in eyes:  # 目に毛がかからないようにする
                length *= smoothstep(EYE_SIZE * 0.7, EYE_SIZE * 1.8, math.dist(p, eye[0]))

            for layer, texels in textures.items():
                # 毛に覆われる地肌は暗くする。足先は毛がないので、脚の毛の色に合わせる
                tone, solid = lerp(1.0 if p[2] > 55.0 else 0.72, 0.58, covered), True
                if layer > 0:
                    along = (layer - 0.6) / LAYERS / max(length, 1e-3)
                    solid = along < 1.0 and distance < 0.52 * math.sqrt(1.0 - along)
                    # 根元は暗く、毛先は明るい。これが毛どうしの影に見える
                    tone = lerp(0.60, 1.16, min(1.0, along) ** 0.8)
                texels.append(tuple(min(255, int(c * tone * shade * light)) for c in color)
                              if solid else None)
    return w, h, textures


def eye_texture():
    texels = []
    for y in range(16):
        for x in range(16):
            r = math.hypot(x - 7.5, y - 7.5)
            if r > 7.6:
                texels.append(None)
            elif math.hypot(x - 5.0, y - 4.5) < 2.0:
                texels.append((255, 250, 240))
            elif r > 6.2:
                texels.append((56, 28, 12))
            else:
                texels.append((22, 14, 12))
    return 16, 16, texels


def encode_texture(texels):
    """16 色 (0 番は透明) に減色し、カラールックアップテーブルと 4 ビットの画素を作る。"""
    solid = [t for t in texels if t is not None]
    lut, index = [0] * 16, {}
    if solid:
        image = Image.new("RGB", (len(solid), 1))
        image.putdata(solid)
        image = image.quantize(15, method=Image.Quantize.MEDIANCUT)
        palette = image.getpalette()
        for color, i in zip(solid, image.tobytes()):
            r, g, b = palette[i * 3:i * 3 + 3]
            lut[i + 1] = 0x8000 | (b >> 3) << 10 | (g >> 3) << 5 | r >> 3
            index[color] = i + 1
    codes = [0 if t is None else index[t] for t in texels]
    data = struct.pack(">16H", *lut)
    data += bytes(codes[i] << 4 | codes[i + 1] for i in range(0, len(codes), 2))
    return data


# ---------------------------------------------------------------- 出力

def main():
    parser = argparse.ArgumentParser(description="Fox.glb をセガサターン用のファー付きモデルに変換する")
    parser.add_argument("--preview", action="store_true", help="テクスチャの一覧を build/fur.png に書く")
    args = parser.parse_args()

    glb = Glb(ROOT / "assets" / "Fox" / "Fox.glb")
    skeleton = Skeleton(glb)
    points, triangles = load_mesh(glb, [skeleton.nodes[j]["name"] for j in skeleton.joints])
    eyes = find_eyes(triangles)

    # 毛の長い四角形、短い四角形、毛のない四角形の順に並べる。
    # 点も同じ順に並べると、どの層も「先頭から何個」と指定するだけで描ける
    groups = ([], [], [])
    for ps, source in make_quads(triangles):
        length = max(p.length for p in ps)
        groups[0 if length >= LONG_FUR else 1 if length > 0.3 else 2].append((orient(ps), source))
    ordered, point_counts = [], []
    seen = set()
    for group in groups:
        for ps, _ in group:
            for p in ps:
                if id(p) not in seen:
                    seen.add(id(p))
                    ordered.append(p)
        point_counts.append(len(ordered))
    eye_quads = [make_eye(e) for e in eyes]
    for ps in eye_quads:
        ordered += ps
    for i, p in enumerate(ordered):
        p.index = i

    source = Image.open(io.BytesIO(glb.view(glb.json["images"][0]["bufferView"])))
    source = source.convert("RGB").resize((512, 512), Image.BOX)
    layer_sets = (tuple(range(1, LAYERS + 1)), tuple(range(2, LAYERS + 1, 2)), ())
    layers = [[] for _ in range(LAYERS + 1)]  # layers[層] = [(四角形の番号, 幅, 高さ, テクセル)]
    quads = []
    for group, layer_set in zip(groups, layer_sets):
        for ps, tris in group:
            w, h, textures = bake_quad(ps, tris, layer_set, eyes, source)
            for layer, texels in textures.items():
                if len(texels) - texels.count(None) >= MIN_TEXELS:
                    layers[layer].append((len(quads), w, h, texels))
            quads.append(ps)
    layers.append([(len(quads) + i, *eye_texture()) for i in range(len(eye_quads))])
    quads += eye_quads

    # FUR.BIN: 層ごとに、四角形の順で { 幅, 高さ, LUT, 画素 } を並べる
    fur, vram = b"", 0
    for layer in layers:
        for _, w, h, texels in layer:
            data = encode_texture(texels)
            fur += struct.pack(">2H", w, h) + data
            vram += (len(data) + 31) & ~31
    (ROOT / "cd" / "FUR.BIN").write_bytes(fur)
    count = sum(map(len, layers))
    print(f"textures: {count}, VDP1 VRAM {vram} bytes")
    assert vram < 440 * 1024

    # FOX.BIN: 座標はサターンの向き (Y が下、Z が奥) に直した 8.8 固定小数点
    clips = b""
    out = struct.pack(">4s4H", b"FOXS", LAYERS, len(CLIPS), len(ordered), len(quads))
    for name, frames in CLIPS:
        duration, poses = skeleton.pose(name, frames)
        out += struct.pack(">2H", frames, round(duration * 60.0))
        for matrices in poses:
            for p in ordered:
                values = [c * s for v in skin(p, matrices) for c, s in zip(v, (1, -1, -1))]
                clips += struct.pack(">9h", *(round(c * 256.0) for c in values))
        print(f"  clip {name}: {frames} frames, {duration:.2f} s")
    for ps in quads:
        out += struct.pack(">4H", *(p.index for p in ps))
    for layer in layers:  # 各層 (地肌、毛、目) で使う点の数と、四角形の番号
        used = max(p.index for quad, *_ in layer for p in quads[quad]) + 1
        out += struct.pack(f">2H{len(layer)}H", used, len(layer), *(quad for quad, *_ in layer))
    out += clips
    (ROOT / "cd" / "FOX.BIN").write_bytes(out)
    sizes = [len(g) for g in groups]
    print(f"quads: long {sizes[0]}, short {sizes[1]}, bare {sizes[2]}; points {point_counts}")
    print(f"FOX.BIN {len(out)} bytes, FUR.BIN {len(fur)} bytes")

    if args.preview:
        sheet = Image.new("RGB", ((MAX_TEXTURE + 1) * 24, (MAX_TEXTURE + 1) * (LAYERS + 1)), (255, 0, 255))
        for row, layer in enumerate(layers[:-1]):
            for col, (_, w, h, texels) in enumerate(layer[:24]):
                for i, t in enumerate(texels):
                    if t:
                        sheet.putpixel((col * (MAX_TEXTURE + 1) + i % w, row * (MAX_TEXTURE + 1) + i // w), t)
        (ROOT / "build").mkdir(exist_ok=True)
        sheet.save(ROOT / "build" / "fur.png")


if __name__ == "__main__":
    main()
