#!/usr/bin/env python3
"""试卷互动讲评课件 —— 打包工具

子命令：
  preview  <试卷.pdf|图片...> -o 目录        把每页渲染成带 5% 网格的 PNG，供 AI 读坐标
  locate   <试卷.pdf> "文字" ["文字"...]     在 PDF 文字层里找文字，输出 页码 + 比例坐标（仅限非扫描 PDF）
  check    paper.json -o 目录                把每道题的截图、空格位置、依据框画出来，并生成「自检报告.html」
  build    paper.json [paper2.json...] -o 课件.html   打包成单个自包含 HTML

数据里出现 $…$ 等公式写法时，build 会自动内嵌 assets/katex（离线，MIT 协议）。
依赖：Pillow；PDF 渲染优先用 PyMuPDF（pip install pymupdf），没有时退回 poppler 的 pdftoppm。
坐标一律用 0~1 的比例：box=[左, 上, 右, 下]（相对整页）；空格 x,y（相对该截图，y 是文字竖直中线）。
"""
import argparse, base64, io, json, os, re, shutil, subprocess, sys, tempfile, datetime
from html import escape as html_escape
from PIL import Image, ImageDraw, ImageFont

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, '..', 'assets', 'template.html')
DPI = 200
IMG_EXT = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tif', '.tiff')


def die(msg):
    print('错误：' + msg, file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- 页面渲染
class Source:
    """一份材料：PDF（多页）或一张图片。"""

    def __init__(self, path, dpi=DPI):
        if not os.path.exists(path):
            die(f'找不到文件 {path}')
        self.path, self.dpi = path, dpi
        self.is_pdf = path.lower().endswith('.pdf')
        self._cache = {}
        self.doc = fitz.open(path) if (self.is_pdf and fitz) else None

    def page_count(self):
        if not self.is_pdf:
            return 1
        if self.doc:
            return len(self.doc)
        out = subprocess.run(['pdfinfo', self.path], capture_output=True, text=True).stdout
        m = re.search(r'Pages:\s+(\d+)', out)
        return int(m.group(1)) if m else 1

    def page(self, n):
        """n 从 1 开始，返回 RGB 的 PIL 图。"""
        if n in self._cache:
            return self._cache[n]
        if not self.is_pdf:
            img = Image.open(self.path).convert('RGB')
        elif self.doc:
            if not 1 <= n <= len(self.doc):
                die(f'{self.path} 没有第 {n} 页')
            pix = self.doc[n - 1].get_pixmap(dpi=self.dpi)
            img = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
        else:
            if not shutil.which('pdftoppm'):
                die('需要 PyMuPDF（pip install pymupdf）或 poppler 的 pdftoppm 来渲染 PDF')
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(['pdftoppm', '-r', str(self.dpi), '-f', str(n), '-l', str(n), '-png',
                                self.path, os.path.join(td, 'p')], check=True)
                f = [x for x in os.listdir(td) if x.endswith('.png')]
                if not f:
                    die(f'{self.path} 没有第 {n} 页')
                img = Image.open(os.path.join(td, f[0])).convert('RGB')
        self._cache[n] = img
        return img

    def crop(self, n, box):
        img = self.page(n)
        W, H = img.size
        x0, y0, x1, y1 = box
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            die(f'截图框不合法 {box}（应为 0~1 的 [左,上,右,下]）')
        return img.crop((round(x0 * W), round(y0 * H), round(x1 * W), round(y1 * H)))

    def search(self, n, text):
        """在第 n 页文字层里搜文字，返回比例坐标的矩形列表 [[x0,y0,x1,y1],...]（同一处命中跨行时有多个）。"""
        if not (self.doc and self.is_pdf):
            return None
        pg = self.doc[n - 1]
        W, H = pg.rect.width, pg.rect.height
        if n not in getattr(self, '_chars', {}):
            # 逐字取出文字和位置，去掉空白，这样跨行、带空格的句子也能匹配
            chars = []
            for bi, blk in enumerate(pg.get_text('rawdict').get('blocks', [])):
                for li, line in enumerate(blk.get('lines', [])):
                    for sp in line.get('spans', []):
                        for ch in sp.get('chars', []):
                            if not ch['c'].strip():
                                continue
                            chars.append((ch['c'], ch['bbox'], (bi, li)))
            self.__dict__.setdefault('_chars', {})[n] = chars
        chars = self._chars[n]
        hay = ''.join(c[0] for c in chars)
        needle = re.sub(r'\s+', '', text)
        hits, start = [], 0
        while needle:
            i = hay.find(needle, start)
            if i < 0:
                break
            start = i + 1
            # 每个命中按行拆成若干矩形
            rects, cur = [], None
            for c, bb, key in chars[i:i + len(needle)]:
                if cur and cur[0] == key and abs(bb[1] - cur[1][1]) < (bb[3] - bb[1]) * 0.6:
                    r = cur[1]
                    cur = (key, [min(r[0], bb[0]), min(r[1], bb[1]), max(r[2], bb[2]), max(r[3], bb[3])])
                    rects[-1] = cur[1]
                else:
                    cur = (key, list(bb))
                    rects.append(cur[1])
            hits.append([[r[0] / W, r[1] / H, r[2] / W, r[3] / H] for r in rects])
        return hits


def grid_png(img, label):
    """在页面上画 5% 网格和刻度，方便 AI 读坐标。"""
    img = img.copy()
    W, H = img.size
    d = ImageDraw.Draw(img, 'RGBA')
    font = _font(max(14, W // 70))
    for i in range(1, 20):
        a = 120 if i % 2 == 0 else 50
        x, y = W * i / 20, H * i / 20
        d.line([(x, 0), (x, H)], fill=(255, 0, 0, a), width=1)
        d.line([(0, y), (W, y)], fill=(0, 0, 255, a), width=1)
        if i % 2 == 0:
            t = f'{i * 5 / 100:.1f}'
            d.text((x + 2, 2), t, fill=(200, 0, 0, 255), font=font)
            d.text((2, y + 2), t, fill=(0, 0, 200, 255), font=font)
    d.text((W - W // 4, H - W // 30), label, fill=(0, 120, 0, 255), font=font)
    return img


def _font(size):
    for f in ['/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc', 'C:/Windows/Fonts/msyh.ttc',
              '/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/STHeiti Light.ttc']:
        if os.path.exists(f):
            try:
                return ImageFont.truetype(f, size)
            except Exception:
                pass
    return ImageFont.load_default()


# ---------------------------------------------------------------- 读取 paper.json
def load_paper(path, dpi):
    with open(path, encoding='utf-8') as f:
        paper = json.load(f)
    dpi = paper.pop('dpi', None) or dpi
    base = os.path.dirname(os.path.abspath(path))
    srcs = {}
    for k, v in (paper.get('sources') or {}).items():
        srcs[k] = Source(v if os.path.isabs(v) else os.path.join(base, v), dpi)
    return paper, srcs


def iter_crop_lists(paper):
    """遍历所有截图列表（题目、阅读材料）。"""
    for p in (paper.get('passages') or {}).values():
        yield p.setdefault('crops', [])
    for sec in paper.get('sections', []):
        for it in sec.get('items', []):
            yield it.setdefault('crops', [])
            for t in it.get('tabs', []) or []:
                if t.get('crops'):
                    yield t['crops']


def resolve_positions(paper, srcs, warn):
    """把 after/quote 这类“按文字定位”的写法换算成比例坐标。"""

    def crop_hits(crop, text):
        s = srcs.get(crop.get('src'))
        if not s:
            return None
        hits = s.search(crop.get('page', 1), text)
        if hits is None:
            return None
        x0, y0, x1, y1 = crop['box']
        cw, ch = x1 - x0, y1 - y0
        out = []
        for hit in hits:
            h = hit[0]
            cx, cy = (h[0] + h[2]) / 2, (h[1] + h[3]) / 2
            if x0 <= cx <= x1 and y0 <= cy <= y1:
                out.append([[(r[0] - x0) / cw, (r[1] - y0) / ch, (r[2] - x0) / cw, (r[3] - y0) / ch] for r in hit])
        return out

    for sec in paper.get('sections', []):
        for it in sec.get('items', []):
            crops = it.get('crops', [])
            for b in it.get('blanks', []) or []:
                if 'px' in b and 'py' in b:  # 整页比例坐标（扫描件推荐）
                    ci = b.get('crop')
                    if ci is None:
                        ci = next((k for k, c in enumerate(crops) if c.get('page', 1) == b.get('page', crops[k].get('page', 1))
                                   and c['box'][0] <= b['px'] <= c['box'][2] and c['box'][1] <= b['py'] <= c['box'][3]), None)
                    if ci is None:
                        warn(f'[{it.get("label")}] 空格「{b.get("answer")}」的整页坐标不在任何截图内')
                        continue
                    bx = crops[ci]['box']
                    cw, ch = bx[2] - bx[0], bx[3] - bx[1]
                    b['crop'] = ci
                    b['x'] = (b.pop('px') - bx[0]) / cw
                    b['y'] = (b.pop('py') - bx[1]) / ch
                    if 'pfs' in b:
                        b['fs'] = round(b.pop('pfs') / cw, 4)
                    if 'pw' in b:
                        b['w'] = b.pop('pw') / cw
                    if 'ph' in b:
                        b['h'] = b.pop('ph') / ch
                    continue
                if 'x' in b and 'y' in b:
                    continue
                anchor = b.get('after') or b.get('before')
                ci = b.get('crop', 0)
                if not anchor or ci >= len(crops):
                    warn(f'[{it.get("label")}] 空格「{b.get("answer")}」缺少 x/y 或 after，已放到答案栏')
                    continue
                hits = crop_hits(crops[ci], anchor)
                if not hits:
                    warn(f'[{it.get("label")}] 空格定位文字「{anchor}」在截图里没找到（扫描件请直接写 x,y）')
                    continue
                n = b.get('nth', 1) - 1
                if n >= len(hits):
                    warn(f'[{it.get("label")}] 「{anchor}」只找到 {len(hits)} 处，nth 超出')
                    continue
                h = hits[n][-1] if b.get('after') else hits[n][0]
                crop = crops[ci]
                cw = crop['box'][2] - crop['box'][0]
                ch = crop['box'][3] - crop['box'][1]
                hh = (h[3] - h[1])
                if b.get('after'):
                    b['x'] = h[2] + b.get('dx', 0.004)
                else:  # before：答案右端贴着锚点左侧
                    b['x'] = h[0] - b.get('dx', 0.004)
                    b['align'] = 'right'
                b['y'] = (h[1] + h[3]) / 2
                b.setdefault('fs', round(hh * ch / cw * 0.95, 4))
            # 习作页“好词好句”标注：整页坐标 boxes → 所在截图内的比例 rects
            for t in it.get('tabs', []) or []:
                tcrops = t.get('crops') or []
                for m in t.get('marks', []) or []:
                    if not m.get('boxes'):
                        continue
                    m['rects'] = []
                    for bx in m.pop('boxes'):
                        cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
                        ci = next((k for k, c in enumerate(tcrops) if (m.get('page') is None or c.get('page', 1) == m['page'])
                                   and c['box'][0] <= cx <= c['box'][2] and c['box'][1] <= cy <= c['box'][3]), None)
                        if ci is None:
                            warn(f'[{it.get("label")}] 「{t.get("name")}」标注「{m.get("label")}」的框不在本页截图内')
                            continue
                        c = tcrops[ci]['box']
                        cw, ch = c[2] - c[0], c[3] - c[1]
                        m['crop'] = ci
                        m['rects'].append([(bx[0] - c[0]) / cw, (bx[1] - c[1]) / ch, (bx[2] - bx[0]) / cw, (bx[3] - bx[1]) / ch])
            # 阅读依据
            pas = it.get('passage')
            pcrops = None
            if isinstance(pas, str):
                pcrops = (paper.get('passages') or {}).get(pas, {}).get('crops')
            elif isinstance(pas, dict):
                pcrops = pas.get('crops')
            for ev in it.get('evidence', []) or []:
                if ev.get('boxes'):  # 整页比例坐标 [[左,上,右,下],...]
                    ev['rects'] = []
                    for bx in ev.pop('boxes'):
                        cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
                        ci = next((k for k, c in enumerate(pcrops or []) if (ev.get('page') is None or c.get('page', 1) == ev['page'])
                                   and c['box'][0] <= cx <= c['box'][2] and c['box'][1] <= cy <= c['box'][3]), None)
                        if ci is None:
                            warn(f'[{it.get("label")}] 依据「{ev.get("label")}」的框不在阅读材料截图内')
                            continue
                        c = pcrops[ci]['box']
                        cw, ch = c[2] - c[0], c[3] - c[1]
                        ev['crop'] = ci
                        ev['rects'].append([(bx[0] - c[0]) / cw, (bx[1] - c[1]) / ch, (bx[2] - bx[0]) / cw, (bx[3] - bx[1]) / ch])
                    continue
                if ev.get('rects') or not ev.get('quote'):
                    continue
                found = False
                for ci, c in enumerate(pcrops or []):
                    hits = crop_hits(c, ev['quote'])
                    if hits:
                        ev['crop'] = ci
                        ev['rects'] = [[r[0], r[1], r[2] - r[0], r[3] - r[1]] for r in hits[0]]
                        found = True
                        break
                if not found:
                    warn(f'[{it.get("label")}] 依据「{ev["quote"][:16]}…」在阅读材料截图里没找到；'
                         f'扫描件请写 rects，或把 quote 改成与原卷一字不差')


# ---------------------------------------------------------------- 子命令
def cmd_preview(a):
    os.makedirs(a.out, exist_ok=True)
    for path in a.files:
        s = Source(path, a.dpi)
        name = os.path.splitext(os.path.basename(path))[0]
        for n in range(1, s.page_count() + 1):
            img = grid_png(s.page(n), f'{name} 第{n}页')
            fn = os.path.join(a.out, f'{name}_p{n}.png')
            img.save(fn)
            print(fn)
    print('\n网格：红色竖线标横向比例 x，蓝色横线标纵向比例 y，每格 0.05。')


def cmd_locate(a):
    if not fitz:
        die('locate 需要 PyMuPDF：pip install pymupdf')
    s = Source(a.pdf)
    if not s.is_pdf:
        die('locate 只支持 PDF')
    for t in a.texts:
        any_ = False
        for n in range(1, s.page_count() + 1):
            for hit in s.search(n, t) or []:
                any_ = True
                x0 = min(r[0] for r in hit); y0 = min(r[1] for r in hit)
                x1 = max(r[2] for r in hit); y1 = max(r[3] for r in hit)
                lines = f'（跨{len(hit)}行）' if len(hit) > 1 else ''
                print(f'「{t}」 第{n}页  box=[{x0:.4f}, {y0:.4f}, {x1:.4f}, {y1:.4f}]{lines}')
        if not any_:
            print(f'「{t}」 没找到（可能是扫描件、或文字有空格/换行差异）')


def collect_warnings(paper):
    out = []
    for sec in paper.get('sections', []):
        for it in sec.get('items', []):
            if it.get('pending'):
                out.append(f'待核对 [{sec.get("name")} {it.get("label")}] '
                           f'{it["pending"] if isinstance(it["pending"], str) else ""}')
            if not it.get('crops') and not it.get('html'):
                out.append(f'[{it.get("label")}] 既没有截图也没有 html')
    return out


def _in01(v, tol=0.002):
    return -tol <= v <= 1 + tol


def lint_item(it):
    """启发式自检：返回 [(级别, 说明)]；'err' 必须处理，'warn' 建议看一眼。"""
    out = []
    typ = it.get('type', 'question')
    for c in it.get('crops', []) or []:
        bx = c.get('box') or [0, 0, 0, 0]
        if not (bx[0] < bx[2] and bx[1] < bx[3] and all(_in01(v) for v in bx)):
            out.append(('err', f'截图范围 box={bx} 不合法（应在 0~1 之间，且左<右、上<下）'))
    pos = []
    for k, b in enumerate(it.get('blanks', []) or []):
        name = '圈选' if b.get('shape') == 'ring' else f'「{b.get("answer", "")}」'
        if 'x' not in b:
            continue
        if not (_in01(b['x']) and _in01(b['y'])):
            out.append(('err', f'空格{name}位置超出截图（x={b["x"]:.3f}, y={b["y"]:.3f}）'))
        if b.get('shape') != 'ring':
            fs = b.get('fs') or 0.03
            if fs < 0.008:
                out.append(('warn', f'空格{name}字号很小（fs={fs:.4f}），投屏可能看不清'))
            if fs > 0.2:
                out.append(('warn', f'空格{name}字号很大（fs={fs:.3f}），确认是否写错'))
            if not str(b.get('answer', '')).strip():
                out.append(('err', f'第 {k + 1} 个空格没有答案'))
        for (ci, x, y, nm) in pos:
            if ci == b.get('crop', 0) and abs(x - b['x']) < 0.012 and abs(y - b['y']) < 0.012:
                out.append(('warn', f'空格{name}与{nm}几乎重叠'))
        pos.append((b.get('crop', 0), b['x'], b['y'], name))
    for ev in it.get('evidence', []) or []:
        for r in ev.get('rects', []) or []:
            if r[2] <= 0 or r[3] <= 0 or not all(_in01(v) for v in (r[0], r[1], r[0] + r[2], r[1] + r[3])):
                out.append(('err', f'依据「{ev.get("label")}」的高亮框超出阅读材料'))
        if not ev.get('rects'):
            out.append(('err', f'依据「{ev.get("label") or ev.get("quote", "")[:12]}」没有定位到原文'))
    has_ans = (it.get('blanks') or it.get('answer') or it.get('answerSteps') or '[[' in (it.get('html') or ''))
    if typ != 'writing' and not has_ans and not it.get('pending'):
        out.append(('err', '没有答案，也没有标“待核对”'))
    if typ == 'reading' and not it.get('evidence'):
        out.append(('warn', '阅读题没有原文依据（“定位材料”按钮会是灰的）'))
    if typ != 'writing' and not it.get('analysis'):
        out.append(('warn', '没有解析'))
    for t in it.get('tabs', []) or []:
        for m in t.get('marks', []) or []:
            if not m.get('rects'):
                out.append(('err', f'「{t.get("name")}」标注「{m.get("label")}」没有定位'))
    for x in iter_strings(it):
        if x.count('$') % 2 == 1:
            out.append(('warn', f'公式的 $ 不成对：{x[:30]}'))
            break
    return out


def _thumb_uri(img, maxw=1100):
    if img.width > maxw:
        img = img.resize((maxw, round(img.height * maxw / img.width)))
    buf = io.BytesIO()
    img.convert('RGB').save(buf, 'JPEG', quality=72)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


def _txt(v):
    return html_escape(re.sub(r'<[^>]+>', '', str(v or '')))


def _draw_rects(img, items, color, font):
    d = ImageDraw.Draw(img, 'RGBA')
    W, H = img.size
    for label, rects in items:
        for r in rects:
            d.rectangle([r[0] * W, r[1] * H, (r[0] + r[2]) * W, (r[1] + r[3]) * H],
                        fill=color + (80,), outline=color + (255,), width=2)
            d.text((r[0] * W, r[1] * H - 24), label, fill=color + (255,), font=font)


def cmd_check(a):
    os.makedirs(a.out, exist_ok=True)
    warns = []
    paper, srcs = load_paper(a.paper, a.dpi)
    resolve_positions(paper, srcs, warns.append)
    font = _font(22)
    idx = 0
    passages = paper.get('passages') or {}
    report = []
    for sec in paper.get('sections', []):
        for it in sec.get('items', []):
            idx += 1
            tiles = []
            for ci, c in enumerate(it.get('crops', [])):
                img = srcs[c['src']].crop(c.get('page', 1), c['box']).copy()
                d = ImageDraw.Draw(img, 'RGBA')
                W, H = img.size
                for b in it.get('blanks', []) or []:
                    if b.get('crop', 0) != ci or 'x' not in b:
                        continue
                    x, y = b['x'] * W, b['y'] * H
                    if b.get('shape') == 'ring':
                        w2, h2 = (b.get('w') or .05) * W / 2, (b.get('h') or .05) * H / 2
                        d.ellipse([x - w2, y - h2, x + w2, y + h2], outline=(210, 0, 0, 255), width=3)
                        continue
                    ans = str(b.get('answer', ''))
                    fs = max(10, int((b.get('fs') or 0.03) * W))
                    f = _font(fs)
                    tw = d.textlength(ans, font=f)
                    if b.get('align') == 'right':
                        x -= tw
                    elif b.get('align') == 'center':
                        x -= tw / 2
                    d.rectangle([x - 2, y - fs * 0.65, x + tw + 2, y + fs * 0.65], fill=(255, 230, 230, 160))
                    d.text((x, y - fs * 0.6), ans, fill=(210, 0, 0, 255), font=f)
                tiles.append(img)
            pas = it.get('passage')
            pas = passages.get(pas) if isinstance(pas, str) else pas
            if pas:
                for ci, c in enumerate(pas.get('crops', [])):
                    img = srcs[c['src']].crop(c.get('page', 1), c['box']).copy()
                    _draw_rects(img, [(ev.get('label', f'依据{k + 1}'), ev.get('rects', []))
                                      for k, ev in enumerate(it.get('evidence', []) or []) if ev.get('crop', 0) == ci],
                                (220, 140, 0), font)
                    tiles.append(img)
            for t in it.get('tabs', []) or []:      # 只画带“好词好句”标注的习作页
                if not t.get('marks'):
                    continue
                for ci, c in enumerate(t.get('crops') or []):
                    img = srcs[c['src']].crop(c.get('page', 1), c['box']).copy()
                    _draw_rects(img, [(m.get('label', ''), m.get('rects', []))
                                      for m in t['marks'] if m.get('crop', 0) == ci], (30, 140, 80), font)
                    tiles.append(img)
            sheet = None
            if tiles:
                Wm = max(t.width for t in tiles)
                Ht = sum(t.height for t in tiles) + 50 + 12 * len(tiles)
                sheet = Image.new('RGB', (Wm, Ht), 'white')
                ImageDraw.Draw(sheet).text((8, 10), f'{sec.get("name")} | {it.get("label")} | {it.get("type", "question")}',
                                           fill=(0, 100, 0), font=font)
                y = 50
                for t in tiles:
                    sheet.paste(t, (0, y))
                    ImageDraw.Draw(sheet).rectangle([0, y, t.width - 1, y + t.height - 1], outline=(0, 160, 0), width=2)
                    y += t.height + 12
                safe = re.sub(r'[\\/:*?"<>|\s]', '_', str(it.get('label') or idx))
                fn = os.path.join(a.out, f'{idx:02d}_{safe}.png')
                sheet.save(fn)
                print(fn)
            report.append((sec, it, lint_item(it), sheet))
    for w in warns + collect_warnings(paper):
        print('⚠ ' + w)
    for sec, it, lint, _ in report:
        for lv, msg in lint:
            print(('✖ ' if lv == 'err' else '· ') + f'[{sec.get("name")} {it.get("label")}] {msg}')
    fn = write_report(a.out, paper, report, warns)
    print(f'\n自检报告：{os.path.abspath(fn)}（交付前逐题看一遍）')


REPORT_CSS = '''
body{font:15px/1.7 "PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif;margin:0;background:#eef3ef;color:#1f2a24}
main{max-width:1180px;margin:0 auto;padding:24px} h1{color:#2f6b4f;margin:0 0 6px}
.sum span{display:inline-block;margin:8px 8px 4px 0;padding:4px 14px;border-radius:20px;background:#fff;font-weight:600}
.sum .e{color:#c8161d} .sum .w{color:#a26400} .sum .p{color:#d9731a} .sum .o{color:#2f6b4f}
table{border-collapse:collapse;width:100%;background:#fff;margin:14px 0 24px;font-size:14px}
td,th{border:1px solid #dde6df;padding:6px 9px;text-align:left;vertical-align:top} th{background:#e3efe7}
tr.err td:nth-child(3){color:#c8161d;font-weight:700} tr.pend td:nth-child(3){color:#d9731a;font-weight:700}
tr.warn td:nth-child(3){color:#a26400} tr.ok td:nth-child(3){color:#2f6b4f}
section{background:#fff;border-radius:10px;padding:14px 18px;margin:0 0 18px;border-left:5px solid #9cc7ad}
section.err{border-left-color:#c8161d} section.pend{border-left-color:#d9731a} section.warn{border-left-color:#e2b23c}
h3{margin:0 0 6px} h3 small{color:#71807a;font-weight:400} li.err{color:#c8161d} li.warn{color:#8a6100} .pd{color:#d9731a}
.ans{background:#f6faf7;border-radius:6px;padding:8px 12px;margin:8px 0;font-size:14px}
img{max-width:100%;border:1px solid #dde6df;border-radius:6px} .no{color:#71807a} a{color:#2f6b4f}
'''


def write_report(out_dir, paper, report, warns):
    n_err = sum(1 for _s, _i, lint, _h in report for lv, _m in lint if lv == 'err') + len(warns)
    n_warn = sum(1 for _s, _i, lint, _h in report for lv, _m in lint if lv == 'warn')
    n_pend = sum(1 for _s, it, _l, _h in report if it.get('pending'))
    rows, cards = [], []
    for k, (sec, it, lint, sheet) in enumerate(report):
        name = html_escape(f'{sec.get("name", "")} {it.get("label", "")}')
        typ = html_escape(it.get('type', 'question'))
        bad = any(lv == 'err' for lv, _ in lint)
        cls = 'err' if bad else ('pend' if it.get('pending') else ('warn' if lint else 'ok'))
        st = {'err': '✖ 需处理', 'pend': '待核对', 'warn': '建议看', 'ok': '✓ 通过'}[cls]
        pend = it.get('pending')
        note = '；'.join(html_escape(m) for _, m in lint)
        if isinstance(pend, str):
            note = ('待核对：' + _txt(pend) + ('；' + note if note else ''))
        rows.append(f'<tr class="{cls}"><td><a href="#i{k}">{name}</a></td><td>{typ}</td><td>{st}</td><td>{note}</td></tr>')
        ans = []
        if pend:
            ans.append('<b class="pd">待核对' + (('：' + _txt(pend)) if isinstance(pend, str) else '') + '</b>')
        bl = [html_escape(str(b.get('answer', ''))) for b in it.get('blanks', []) or [] if b.get('shape') != 'ring']
        rings = sum(1 for b in it.get('blanks', []) or [] if b.get('shape') == 'ring')
        if bl:
            ans.append('原位答案：' + '　'.join(bl))
        if rings:
            ans.append(f'圈选 {rings} 处')
        for s_ in it.get('answerSteps') or ([it['answer']] if it.get('answer') else []):
            ans.append('答案：' + _txt(s_))
        if it.get('analysis'):
            ans.append('解析：' + _txt(it['analysis']))
        for ev in it.get('evidence', []) or []:
            ans.append(f'依据「{html_escape(ev.get("label", ""))}」' + (f'：{html_escape(ev["quote"])}' if ev.get('quote') else ''))
        for t in it.get('tabs', []) or []:
            ans.append(f'习作页「{html_escape(t.get("name", ""))}」' + ('（原创示例）' if t.get('original') else '') +
                       (f' · 病文升格 {len(t["upgrade"])} 组' if t.get('upgrade') else '') +
                       (f' · 好词好句 {len(t["marks"])} 处' if t.get('marks') else ''))
        li = ''.join(f'<li class="{lv}">{html_escape(m)}</li>' for lv, m in lint)
        img = f'<img src="{_thumb_uri(sheet)}">' if sheet else '<div class="no">（无截图，题目为文字）</div>'
        cards.append(f'<section id="i{k}" class="{cls}"><h3>{name} <small>{typ} · {st}</small></h3>'
                     + (f'<ul>{li}</ul>' if li else '') + f'<div class="ans">{"<br>".join(ans)}</div>{img}</section>')
    title = html_escape(paper.get('title') or paper.get('short') or '试卷')
    glob = ''.join(f'<li class="err">{html_escape(w)}</li>' for w in warns)
    ok = sum(1 for _s, it, lint, _h in report if not lint and not it.get('pending'))
    html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>自检报告 · ' + title + '</title><style>'
            + REPORT_CSS + '</style></head><body><main>'
            + f'<h1>自检报告 · {title}</h1><div style="color:#71807a">生成于 {datetime.datetime.now():%Y-%m-%d %H:%M}'
            + ' · 图中红字＝原位答案，红圈＝圈选，橙框＝阅读依据，绿框＝好词好句</div>'
            + f'<div class="sum"><span>共 {len(report)} 题</span><span class="o">通过 {ok}</span><span class="e">需处理 {n_err}</span>'
            + f'<span class="w">建议看 {n_warn}</span><span class="p">待核对 {n_pend}</span></div>'
            + (f'<ul>{glob}</ul>' if glob else '')
            + '<table><tr><th>题目</th><th>类型</th><th>状态</th><th>说明</th></tr>' + ''.join(rows) + '</table>'
            + ''.join(cards) + '</main></body></html>')
    fn = os.path.join(out_dir, '自检报告.html')
    with open(fn, 'w', encoding='utf-8') as f:
        f.write(html)
    return fn


def to_data_uri(img, quality):
    buf = io.BytesIO()
    img.save(buf, 'WEBP', quality=quality, method=6)
    return 'data:image/webp;base64,' + base64.b64encode(buf.getvalue()).decode()


MATH_RE = re.compile(r'\$\$.+?\$\$|\\\(.+?\\\)|\\\[.+?\\\]|\$[^$\n]+?\$', re.S)


def iter_strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for k, v in o.items():
            if k not in ('asset', 'src'):
                yield from iter_strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from iter_strings(v)


def has_math(papers):
    """数据里出现 $…$ / $$…$$ / \\(…\\) / \\[…\\] 时才内嵌 KaTeX（约 0.4 MB）；也可在试卷里写 "math": true 强制开启。"""
    return any(p.get('math') for p in papers) or any(MATH_RE.search(x) for x in iter_strings(papers))


def katex_block():
    d = os.path.join(os.path.dirname(TEMPLATE), 'katex')
    with open(os.path.join(d, 'katex.min.css'), encoding='utf-8') as f:
        css = f.read()

    def font(m):
        fn = os.path.join(d, 'fonts', m.group(1) + '.woff2')
        with open(fn, 'rb') as f:
            return 'src:url(data:font/woff2;base64,' + base64.b64encode(f.read()).decode() + ') format("woff2")'
    css = re.sub(r'src:url\(fonts/([\w-]+)\.woff2\)[^;}]*', font, css)
    with open(os.path.join(d, 'katex.min.js'), encoding='utf-8') as f:
        js = f.read()
    return ('<!-- KaTeX 0.16.22 · MIT License · Copyright (c) 2013-2020 Khan Academy and other contributors -->\n'
            '<style>' + css + '</style>\n<script>' + js + '</script>')


def cmd_build(a):
    with open(TEMPLATE, encoding='utf-8') as f:
        tpl = f.read()
    assets, keymap, papers, warns = {}, {}, [], []

    def asset_for(srcs, c):
        key = (os.path.abspath(srcs[c['src']].path), c.get('page', 1), tuple(round(v, 5) for v in c['box']))
        if key not in keymap:
            img = srcs[c['src']].crop(c.get('page', 1), c['box'])
            aid = f'a{len(assets) + 1}'
            assets[aid] = to_data_uri(img, a.quality)
            keymap[key] = (aid, img.width, img.height)
        aid, w, h = keymap[key]
        return {'asset': aid, 'w': w, 'h': h}

    for pth in a.papers:
        paper, srcs = load_paper(pth, a.dpi)
        resolve_positions(paper, srcs, warns.append)
        for sec in paper.get('sections', []):
            for it in sec.get('items', []):
                warns += [f'[{sec.get("name")} {it.get("label")}] {m}' for lv, m in lint_item(it) if lv == 'err']
        for cl in iter_crop_lists(paper):
            for i, c in enumerate(cl):
                if c.get('src') not in srcs:
                    die(f'{pth}: 截图引用了未声明的 src「{c.get("src")}」')
                cl[i] = {**asset_for(srcs, c), 'src': c['src'], 'page': c.get('page', 1), 'box': c['box']}
        warns += collect_warnings(paper)
        paper.pop('sources', None)
        paper.setdefault('id', os.path.splitext(os.path.basename(pth))[0])
        papers.append(paper)

    data = {'papers': papers, 'assets': assets,
            'built': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}
    js = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    title = papers[0].get('title', '试卷讲评') if len(papers) == 1 else '试卷讲评课件'
    tpl = tpl.replace('<!--KATEX-->', katex_block() if has_math(papers) else '', 1)
    html = tpl.replace('__PAPER_DATA__', js, 1).replace('__TITLE__', title, 1)
    out = a.out or os.path.splitext(a.papers[0])[0] + '_讲评课件.html'
    with open(out, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f'已生成：{os.path.abspath(out)}  （{len(html) / 1024 / 1024:.1f} MB，{len(assets)} 张截图）')
    for w in warns:
        print('⚠ ' + w)
    if has_math(papers):
        print('已内嵌 KaTeX 公式渲染（离线）')
    print('提示：交付前先运行 check 生成「自检报告.html」逐题核对')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('preview'); p.add_argument('files', nargs='+'); p.add_argument('-o', '--out', default='_preview')
    p.add_argument('--dpi', type=int, default=110); p.set_defaults(fn=cmd_preview)
    p = sub.add_parser('locate'); p.add_argument('pdf'); p.add_argument('texts', nargs='+'); p.set_defaults(fn=cmd_locate)
    p = sub.add_parser('check'); p.add_argument('paper'); p.add_argument('-o', '--out', default='_check')
    p.add_argument('--dpi', type=int, default=110); p.set_defaults(fn=cmd_check)
    p = sub.add_parser('build'); p.add_argument('papers', nargs='+'); p.add_argument('-o', '--out')
    p.add_argument('--dpi', type=int, default=DPI); p.add_argument('--quality', type=int, default=82)
    p.set_defaults(fn=cmd_build)
    a = ap.parse_args()
    a.fn(a)


if __name__ == '__main__':
    main()
