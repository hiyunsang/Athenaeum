# -*- coding: utf-8 -*-
"""연구자가 가진 그림 파일(PNG · JPG · TIFF · SVG · PDF …) → 원고의 그림 (2027-01-02).

사용자: '아테네움에서 그림은 어디에 넣지? 어디서 수정하지 넣는걸?' → '현재 그림파일들도 보고 수정할거는 다시 넣고'.
넣은 파일은 온 그대로 둔다(투고할 때 쓸 원본). 화면 · 워드 · Claude 가 볼 PNG 는 따로 만든다.
PDF 는 벡터라 크게 그리고 둘레의 흰 여백을 잘라 낸다. 여러 쪽이면 쪽 그림부터 돌려주고 고르게 한다(PowerPoint 를 PDF 로 저장한 파일).
.pptx 는 받지 않는다 — PowerPoint 를 띄우지 않고는(CLAUDE.md 3절) 정확한 그림이 나오지 않는다. 그림을 골라 복사해 붙여 넣거나 PDF 로.
PIL 이 없는 포터블판에서는 PyMuPDF 로 읽는다."""
import io, os, re, threading

RENDER_PX = 4500                 # PDF · SVG 를 그릴 때의 긴 변 — 두 단 폭(190 mm)에서 600 dpi
SHOW_PX = 6000                   # 이보다 큰 사진은 보일 PNG 만 줄인다 (원본은 그대로)
THUMB_PX = 420
MAX_PAGES = 80
_WHITE = bytes(255 if i >= 250 else i for i in range(256))
_LOCK = threading.Lock()         # MuPDF 는 여러 스레드에서 한꺼번에 부르면 안 된다
_PPT = "PowerPoint 파일은 그대로 넣을 수 없습니다 — PowerPoint 에서 그림을 골라 복사(Ctrl+C)한 뒤 여기서 Ctrl+V 하거나, PDF 로 저장해 그 PDF 를 넣어 주세요."
_BAD = {".pptx": _PPT, ".ppt": _PPT,
        ".heic": "아이폰 사진(HEIC)은 JPG 로 바꿔 넣어 주세요.",
        ".emf": "EMF · WMF 는 읽지 못합니다 — PNG · SVG · PDF 로 저장해 넣어 주세요.",
        ".wmf": "EMF · WMF 는 읽지 못합니다 — PNG · SVG · PDF 로 저장해 넣어 주세요."}
_IMG = (".png", ".jpg", ".tif", ".gif", ".bmp", ".webp")


def sniff(data, name=""):
    """파일의 꼴 — 이름보다 알맹이를 먼저 본다 (붙여 넣은 그림은 이름이 다 image.png 다)"""
    h = data[:64]
    if h.startswith(b"\x89PNG"):
        return ".png"
    if h.startswith(b"\xff\xd8"):
        return ".jpg"
    if b"%PDF-" in data[:1024]:
        return ".pdf"
    if h[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        return ".tif"
    if h.startswith(b"GIF8"):
        return ".gif"
    if h.startswith(b"RIFF") and h[8:12] == b"WEBP":
        return ".webp"
    if h.startswith(b"BM"):
        return ".bmp"
    if h[40:44] == b" EMF":
        return ".emf"
    if h[4:8] == b"ftyp" and h[8:12] in (b"heic", b"heix", b"mif1", b"hevc"):
        return ".heic"
    if re.search(rb"<svg[\s>]", data[:6000]):
        return ".svg"
    return os.path.splitext(name or "")[1].lower() or "?"


def check(ext):
    if ext in _IMG or ext in (".svg", ".pdf"):
        return
    raise RuntimeError(_BAD.get(ext) or "이 파일은 그림으로 읽지 못합니다 (%s) — PNG · JPG · TIFF · SVG · PDF 를 넣어 주세요." % ext)


# ---------- PDF ----------
def _pdf(data):
    import fitz
    d = fitz.open(stream=data, filetype="pdf")
    if d.needs_pass:
        raise RuntimeError("암호가 걸린 PDF 입니다 — 암호를 풀어 저장한 뒤 넣어 주세요.")
    if not len(d):
        raise RuntimeError("쪽이 없는 PDF 입니다.")
    return d


def page_count(data):
    with _LOCK:
        return len(_pdf(data))


def _ink(pg):
    """쪽에서 둘레의 흰 여백을 뺀 네모(조금 넉넉히). 빈 쪽이면 쪽 전체."""
    import fitz
    z = 2.0
    pix = pg.get_pixmap(matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, alpha=False)
    s, w, st = pix.samples.translate(_WHITE), pix.width, pix.stride
    x0, x1, y0, y1 = w, 0, None, 0
    for y in range(pix.height):
        row = s[y * st:y * st + w]
        left = w - len(row.lstrip(b"\xff"))
        if left >= w:
            continue
        x0 = min(x0, left); x1 = max(x1, len(row.rstrip(b"\xff")))
        y0 = y if y0 is None else y0
        y1 = y + 1
    if y0 is None:
        return pg.rect
    m = 6                        # 선 끝이 잘리지 않게 3pt
    r = fitz.Rect((x0 - m) / z, (y0 - m) / z, (x1 + m) / z, (y1 + m) / z)
    r = fitz.Rect(r.x0 + pg.rect.x0, r.y0 + pg.rect.y0, r.x1 + pg.rect.x0, r.y1 + pg.rect.y0)
    return r & pg.rect


def thumbs(data, out_dir, base):
    """쪽마다 작은 그림 → [{n, img}]"""
    import fitz
    out = []
    with _LOCK:
        d = _pdf(data)
        for i in range(min(len(d), MAX_PAGES)):
            pg = d[i]
            z = THUMB_PX / max(pg.rect.width, pg.rect.height, 1)
            fn = "%s_p%d.png" % (base, i + 1)
            pg.get_pixmap(matrix=fitz.Matrix(z, z), alpha=False).save(os.path.join(out_dir, fn))
            out.append({"n": i + 1, "img": fn})
    return out


def _pdf_make(data, page, png, orig):
    import fitz
    with _LOCK:
        d = _pdf(data)
        if not 1 <= page <= len(d):
            raise RuntimeError("그 쪽이 없습니다 (%d쪽짜리 파일)" % len(d))
        pg = d[page - 1]
        box = _ink(pg)
        z = min(RENDER_PX / max(box.width, box.height, 1), 20.0)
        pix = pg.get_pixmap(matrix=fitz.Matrix(z, z), clip=box, alpha=False)
        pix.save(png)
        one = fitz.open()        # 원본은 그 쪽만, 여백을 잘라 — 벡터 그대로라 투고 파일로 쓸 수 있다
        one.insert_pdf(d, from_page=page - 1, to_page=page - 1)
        if not pg.rotation:
            try:
                one[0].set_cropbox(box)
            except Exception:
                pass
        one.save(orig, garbage=3, deflate=True)
        return pix.width, pix.height


# ---------- 사진 · 캡처 ----------
def _img_make(data, ext, png):
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return _img_fitz(data, ext, png)
    im = Image.open(io.BytesIO(data))
    im.load()
    if ext == ".png" and max(im.size) <= SHOW_PX and im.mode in ("RGB", "RGBA", "L", "LA", "P", "1"):
        with open(png, "wb") as f:
            f.write(data)
        return im.size
    im = ImageOps.exif_transpose(im)
    if im.mode.startswith("I") or im.mode == "F":      # 16비트 회색(현미경 · 카메라의 TIFF) → 8비트: 담긴 비트 수대로 고르게
        import array
        hi = im.getextrema()[1]
        top = 255.0 if hi <= 255 else 4095.0 if hi <= 4095 else 65535.0
        im = im.convert("F").point(lambda v: v * (255.0 / top)).convert("L")
    elif im.mode == "P" and "transparency" in im.info:
        im = im.convert("RGBA")
    elif im.mode not in ("RGB", "RGBA", "L", "LA"):
        im = im.convert("RGB")
    if max(im.size) > SHOW_PX:
        im.thumbnail((SHOW_PX, SHOW_PX), Image.LANCZOS)
    im.save(png, "PNG")
    return im.size


def _img_fitz(data, ext, png):
    import fitz
    with _LOCK:
        pix = fitz.Pixmap(data)
        if pix.colorspace is not None and pix.colorspace.n > 3:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        k = SHOW_PX / float(max(pix.width, pix.height))
        if k < 1:
            pix = fitz.Pixmap(pix, int(pix.width * k), int(pix.height * k), None)
        elif ext == ".png":
            with open(png, "wb") as f:
                f.write(data)
            return pix.width, pix.height
        pix.save(png)
        return pix.width, pix.height


# ---------- SVG ----------
_UNIT = {"": 1.0, "px": 1.0, "pt": 96 / 72.0, "pc": 16.0, "in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4}


def svg_px(svg):
    """SVG 의 크기(px) — width · height 가 없으면 viewBox 에서"""
    head = re.search(r"<svg\b[^>]*>", svg, re.S)
    head = head.group(0) if head else ""

    def side(k):
        m = re.search(r"\s%s\s*=\s*[\"']\s*([\d.]+)\s*([a-z]*)" % k, head)
        return float(m.group(1)) * _UNIT[m.group(2)] if m and m.group(2) in _UNIT else 0
    w, h = side("width"), side("height")
    vb = re.search(r"viewBox\s*=\s*[\"']\s*[-\d.e]+[\s,]+[-\d.e]+[\s,]+([\d.e]+)[\s,]+([\d.e]+)", head)
    if not (w and h) and vb:
        w, h = float(vb.group(1)), float(vb.group(2))
    return w or 1280.0, h or 720.0


def _svg_make(data, png, orig, render):
    txt = data.decode("utf-8-sig", "replace")
    txt = re.sub(r"(?is)<script\b.*?</script\s*>|<script\b[^>]*/>", "", txt)
    w, h = svg_px(txt)
    m = re.search(r"<svg\b[^>]*>", txt, re.S)
    if m and not re.search(r"viewBox\s*=", m.group(0)):       # 크기만 있고 viewBox 가 없으면 넣어 준다 — 아래에서 창에 맞춰 키운다
        txt = txt[:m.end() - 1].rstrip("/") + " viewBox='0 0 %g %g'" % (w, h) + txt[m.end() - 1:]
    with io.open(orig, "w", encoding="utf-8") as f:
        f.write(txt)
    k = max(1, min(8, int(RENDER_PX / max(w, h))))
    W, H = max(1, int(round(w))), max(1, int(round(h)))
    if not render(orig, png, W, H, k):
        raise RuntimeError("SVG 를 그림으로 바꾸지 못했습니다 (Edge 가 필요합니다) — PNG 나 PDF 로 넣어 주세요.")
    return W * k, H * k


def make(data, ext, out_dir, base, page, render):
    """온 파일 → {png, orig, w, h}. png = 보일 그림, orig = 온 그대로의 파일(PNG 면 둘이 같아 적지 않는다). render = SVG 를 그리는 함수."""
    check(ext)
    png, orig = os.path.join(out_dir, base + ".png"), os.path.join(out_dir, base + "_orig" + ext)
    if ext == ".pdf":
        w, h = _pdf_make(data, page or 1, png, orig)
    elif ext == ".svg":
        w, h = _svg_make(data, png, orig, render)
    else:
        try:
            w, h = _img_make(data, ext, png)
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError("그림 파일을 열지 못했습니다 — " + str(e)[:120])
        if ext == ".png" and os.path.getsize(png) == len(data):
            return {"png": base + ".png", "w": w, "h": h}
        with open(orig, "wb") as f:
            f.write(data)
    return {"png": base + ".png", "orig": os.path.basename(orig), "w": w, "h": h}
