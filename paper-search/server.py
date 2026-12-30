# -*- coding: utf-8 -*-
"""Athenaeum 로컬 서버 (논문 수집·검색·읽기·원고). Athenaeum_실행.bat 또는 시작프로그램의 Athenaeum_시작.vbs 로 실행."""
import gzip
import hashlib
import io
import html as html_mod
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import logging
logging.getLogger("pypdf").setLevel(logging.ERROR)   # pypdf 의 글꼴 인코딩 경고(fontTools 관련)는 동작에 영향 없음
import rules
import intake   # 논문 수집 (다운로드 폴더 감시 → Crossref → 보관). 예전 paper-organizer 를 이 폴더로 합친 것
import pagealign   # 번역 정렬표의 문장 → PDF 쪽 (number_chunks · tools/realign_pages.py 공용, 2026-11-08)
import qrmin       # QR 그리기 — 다른 기기 연결 도우미(/connect)가 휴대폰에 줄 주소 (2026-11-11)

ARCHIVE = os.path.join(os.path.dirname(BASE), "논문모음")   # 저장소 루트\논문모음 (배포용: 어느 폴더에 두어도 동작)
PORT = int(os.environ.get("ATHENAEUM_PORT", "8770"))   # 시험용으로 다른 포트에 띄울 때: set ATHENAEUM_PORT=8790
TAGS_PATH = os.path.join(BASE, "tags.json")
LABELS_PATH = os.path.join(BASE, "labels.json")
LABEL_META_KEY = "_체계"   # labels.json 의 예약 키: {"고정": [편집 불가 묶음], "트리": {묶음: [라벨 | {"name", "kids"}]}, "새라벨": {라벨: {t, group, parent, paper}}}


def label_groups(groups):
    """labels.json 에서 실제 라벨 묶음만 (예약 키 제외). 순서 유지."""
    return {g: ls for g, ls in groups.items() if not g.startswith("_") and isinstance(ls, list)}


def label_meta(groups):
    m = groups.get(LABEL_META_KEY)
    if not isinstance(m, dict):
        m = {}
    m.setdefault("고정", ["유형"]); m.setdefault("트리", {}); m.setdefault("새라벨", {})
    groups[LABEL_META_KEY] = m
    return m


def catalog_is_initial(groups):
    """라벨 체계가 아직 안 만들어진 상태 — 고정 묶음(유형) 밖에 라벨이 하나도 없음.
    배포판은 빈 체계로 나간다(원작자의 기계가공 체계를 남에게 강요하지 않기 위해). 이 상태에서는 새 논문에 Claude 분류를 걸지 않고,
    논문이 10편쯤 모이면 홈에서 '라벨 체계 설정 ↗' 로 Claude 에게 체계 설계를 맡기라고 권한다."""
    meta = label_meta(groups)
    return not any(v for g, v in label_groups(groups).items() if g not in meta["고정"])


def catalog_nudge(groups, n):
    """홈 화면의 체계 권유. initial: 빈 체계 + 논문 10편 이상 / grow: 체계를 만들거나 전체 재분류한 시점(분류기준편수)보다
    max(10, 기준/2) 편 이상 늘었을 때. '나중에' 를 누르면(알림보류편수) 그 편수부터 같은 폭만큼 더 늘어야 다시 권한다."""
    meta = label_meta(groups)
    later = int(meta.get("알림보류편수", 0) or 0)
    if catalog_is_initial(groups):
        return {"kind": "initial", "n": n} if n >= 10 and n - later >= 10 else None
    base = meta.get("분류기준편수")
    if base is None:
        return None
    base = int(base); step = max(10, base // 2)
    return {"kind": "grow", "n": n, "base": base} if n - base >= step and n - later >= step else None


def _tree_find(tree, name):
    for node in tree:
        if isinstance(node, dict):
            if node.get("name") == name:
                return node
            hit = _tree_find(node.get("kids", []), name)
            if hit:
                return hit
    return None


def _tree_remove_label(tree, label):
    """트리에서 라벨(문자열)을 모두 지운다."""
    i = 0
    while i < len(tree):
        node = tree[i]
        if isinstance(node, dict):
            _tree_remove_label(node.setdefault("kids", []), label); i += 1
        elif node == label:
            tree.pop(i)
        else:
            i += 1


def _tree_names(tree):
    out = []
    for node in tree:
        if isinstance(node, dict):
            out.append(node.get("name", "")); out += _tree_names(node.get("kids", []))
    return out


def apply_new_labels(items, paper=""):
    """Claude 가 제안한 새 라벨을 검사해 체계에 넣는다 (묶음이 있어야 하고, 고정 묶음은 제외, 최대 2개). 채택된 라벨 이름 목록."""
    out = []
    if not items:
        return out
    with _lock:
        groups = load_json(LABELS_PATH, {}); meta = label_meta(groups); real = label_groups(groups)
        existing = {l.lower(): l for ls in real.values() for l in ls}
        changed = False
        for it in items[:2]:
            if not isinstance(it, dict):
                continue
            name = re.sub(r"\s+", " ", str(it.get("label", ""))).strip(" .,;")
            g = str(it.get("group", "")).strip(); parent = str(it.get("parent") or "").strip()
            if not name or len(name) > 30 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9 \-/+.()]*$", name):
                continue
            if g not in real or g in meta["고정"]:
                continue
            if name.lower() in existing:
                out.append(existing[name.lower()]); continue
            groups[g].append(name)
            tree = meta["트리"].setdefault(g, [])
            node = _tree_find(tree, parent) if parent else None
            if node is not None:
                node.setdefault("kids", []).append(name)
            meta["새라벨"][name] = {"t": time.time(), "group": g, "parent": parent if node is not None else "", "paper": (paper or "")[:80]}
            existing[name.lower()] = name; out.append(name); changed = True
        if changed:
            save_json(LABELS_PATH, groups)
    return out


def label_counts():
    """라벨별 논문 수 (확정 라벨 기준)."""
    tags = load_json(TAGS_PATH, {}); have = set(archive_pdfs()); c = {}
    for f, e in tags.items():
        if f in have:
            for l in e.get("labels", []):
                c[l] = c.get(l, 0) + 1
    return c, len(have)


def propose_taxonomy(field="", use_titles=True, n_groups=6, keep_existing=True):
    """Claude 가 분야 설명 + 내 논문 제목들을 보고 라벨 체계(묶음 → 하위 분류 → 라벨)를 제안. 유형 묶음은 제외."""
    groups = load_json(LABELS_PATH, {}); meta = label_meta(groups); real = label_groups(groups)
    titles = []
    if use_titles:
        tags = load_json(TAGS_PATH, {})
        for f in archive_pdfs():
            t = (tags.get(f, {}).get("title") or parse_name(f)["title"] or "").strip()
            if t:
                titles.append(t[:140])
    titles = titles[:300]
    existing = "\n".join("[%s] %s" % (g, ", ".join(ls)) for g, ls in real.items() if g not in meta["고정"])
    n_groups = max(3, min(10, int(n_groups or 6)))
    prompt = ("당신은 학술 문헌 분류 체계를 설계하는 사서다. 한 연구자의 논문 서재를 라벨로 검색할 수 있게, 묶음(큰 제목) → 하위 분류(선택) → 라벨의 체계를 설계하라.\n"
              "규칙:\n- 묶음은 %d개 안팎, 이름은 한국어 2~8자 (예: 재료, 공정·규모, 현상, 방법, 대상 생물, 기술). '유형'(Review 등)과 '저널'은 따로 관리하므로 만들지 마라.\n"
              "- 라벨은 영어 Title Case, 2~4 단어 이내, 검색에 쓰이는 구체적 개념. 묶음마다 6~25개. 서로 겹치는 뜻의 라벨은 하나로.\n"
              "- 라벨이 많은 묶음은 하위 분류(예: 금속/세라믹)로 나눠라. 하위 분류 이름은 한국어.\n"
              "- 논문 제목 목록이 있으면 실제로 나오는 개념을 우선하고, 그 분야에서 앞으로 나올 만한 개념도 조금 보태라.\n"
              "%s"
              "- JSON 한 줄만: {\"groups\": [{\"name\": \"...\", \"why\": \"이 묶음의 뜻 한 줄\", \"subgroups\": [{\"name\": \"...\", \"labels\": [\"...\"]}], \"labels\": [\"하위 분류에 안 넣는 라벨\"]}], \"note\": \"설계 요지 한두 문장(한국어)\"}\n\n"
              % (n_groups, ("- 아래 '지금 체계'의 라벨 이름과 뜻이 같으면 표기를 그대로 써라 (논문에 이미 붙어 있음).\n" if keep_existing and existing else ""))
              + ("[분야·관심사]\n" + field.strip() + "\n\n" if field.strip() else "")
              + (("[지금 체계]\n" + existing + "\n\n") if keep_existing and existing else "")
              + (("[논문 제목 %d편]\n" % len(titles) + "\n".join(titles)) if titles else "(논문 제목 없음 - 분야 설명만으로 설계)"))
    r = ask_claude_json(prompt, timeout=300)
    if not r or not isinstance(r.get("groups"), list):
        return None
    clean = []
    for g in r["groups"]:
        if not isinstance(g, dict) or not str(g.get("name", "")).strip():
            continue
        name = str(g["name"]).strip()[:12]
        if name in meta["고정"] or name.startswith("_"):
            continue
        subs = []
        for sg in g.get("subgroups") or []:
            if isinstance(sg, dict) and str(sg.get("name", "")).strip():
                subs.append({"name": str(sg["name"]).strip()[:20], "labels": [str(x).strip()[:30] for x in (sg.get("labels") or []) if str(x).strip()]})
        clean.append({"name": name, "why": str(g.get("why", ""))[:80], "subgroups": subs, "labels": [str(x).strip()[:30] for x in (g.get("labels") or []) if str(x).strip()]})
    return {"groups": clean, "note": str(r.get("note", ""))[:200]} if clean else None


def apply_taxonomy(proposal, mode="merge"):
    """제안된 체계를 적용. replace: 고정 묶음(유형)만 남기고 교체 + 논문의 옛 라벨 정리. merge: 없는 묶음·분류·라벨만 추가."""
    with _lock:
        groups = load_json(LABELS_PATH, {}); meta = label_meta(groups); real = label_groups(groups)
        if mode == "replace":
            new = {g: real[g] for g in meta["고정"] if g in real}
            tree = {g: meta["트리"][g] for g in meta["고정"] if g in meta["트리"]}
        else:
            new = dict(real); tree = dict(meta["트리"])
        for g in proposal.get("groups", []):
            gname = g["name"]
            if gname in meta["고정"]:
                continue
            new.setdefault(gname, []); tree.setdefault(gname, [])
            have = {x.lower() for x in new[gname]}
            for sg in g.get("subgroups", []):
                node = _tree_find(tree[gname], sg["name"])
                if node is None:
                    node = {"name": sg["name"], "kids": []}; tree[gname].append(node)
                for l in sg.get("labels", []):
                    if l.lower() not in have:
                        new[gname].append(l); have.add(l.lower())
                    if l not in node["kids"] and l not in tree[gname]:
                        node.setdefault("kids", []).append(l)
            for l in g.get("labels", []):
                if l.lower() not in have:
                    new[gname].append(l); have.add(l.lower())
        out = dict(new)
        out[LABEL_META_KEY] = {"고정": meta["고정"], "트리": {k: v for k, v in tree.items() if v}, "새라벨": {} if mode == "replace" else meta["새라벨"],
                               "분류기준편수": len(archive_pdfs())}   # 홈의 '다시 분류' 권유는 여기서부터 늘어난 만큼으로 판단
        save_json(LABELS_PATH, out)
        if mode == "replace":
            valid = set(sum(label_groups(out).values(), []))
            tags = load_json(TAGS_PATH, {})
            for e in tags.values():
                e["labels"] = [l for l in e.get("labels", []) if l in valid]
                e["suggested"] = [l for l in e.get("suggested", []) if l in valid]
            save_json(TAGS_PATH, tags)
    return out


_reclass = {"running": False, "done": 0, "total": 0, "failed": 0, "current": ""}


def reclassify_all():
    """모든 논문을 현재 체계로 다시 분류 (3편 동시). 사용자가 끈 라벨(rejected)은 다시 붙이지 않음."""
    if _reclass["running"]:
        return False
    files = archive_pdfs()
    _reclass.update(running=True, done=0, total=len(files), failed=0, current="")
    with _lock:
        g = load_json(LABELS_PATH, {}); m = label_meta(g)
        m["분류기준편수"] = len(files); m.pop("알림보류편수", None)
        save_json(LABELS_PATH, g)

    def work(q):
        while True:
            try:
                f = q.pop()
            except IndexError:
                return
            _reclass["current"] = f
            try:
                with _lock:
                    tags = load_json(TAGS_PATH, {})
                e = tags.get(f, {})
                title = e.get("title") or parse_name(f)["title"]
                text = (_texts_cache or load_json(TEXTS_PATH, {})).get(f, "")
                groups = load_json(LABELS_PATH, {})
                picked = classify_with_claude(title, rules.keyword_section(text), text[:6000], groups)
                with _lock:
                    tags = load_json(TAGS_PATH, {})
                    cur = tags.setdefault(f, {"labels": [], "suggested": [], "rejected": [], "title": title})
                    if picked is not None:
                        rej = set(cur.get("rejected", []))
                        cur["labels"] = [l for l in picked if l not in rej]
                        cur["suggested"] = [l for l in cur.get("suggested", []) if l not in cur["labels"] and l not in rej]
                        cur.pop("claude_tries", None)
                    else:
                        _reclass["failed"] += 1
                    save_json(TAGS_PATH, tags)
            except Exception:
                _reclass["failed"] += 1
            _reclass["done"] += 1

    def run():
        q = list(reversed(files))
        ts = [threading.Thread(target=work, args=(q,), daemon=True) for _ in range(3)]
        for t in ts: t.start()
        for t in ts: t.join()
        _reclass.update(running=False, current="")
    threading.Thread(target=run, daemon=True).start()
    return True


def edit_labels(body):
    """라벨 체계 편집 (홈 사이드바 '체계 편집'). op 없으면 예전 방식(묶음에 라벨 추가). 바뀐 labels.json 전체를 돌려준다."""
    op = body.get("op") or "add_label"
    with _lock:
        groups = load_json(LABELS_PATH, {}); meta = label_meta(groups); real = label_groups(groups)
        tags = None

        def load_tags():
            return load_json(TAGS_PATH, {})

        def rename_in_tags(old, new):
            t = load_tags(); n = 0
            for e in t.values():
                for k in ("labels", "suggested", "rejected"):
                    if old in e.get(k, []):
                        e[k] = [new if x == old else x for x in e[k]] if new else [x for x in e[k] if x != old]; n += 1
            save_json(TAGS_PATH, t); return n

        g = (body.get("group") or "").strip(); label = (body.get("label") or "").strip(); parent = (body.get("parent") or "").strip()
        if op == "add_label":
            if g in real and label and label not in real[g]:
                groups[g].append(label)
                if parent:
                    node = _tree_find(meta["트리"].setdefault(g, []), parent)
                    if node is not None:
                        node.setdefault("kids", []).append(label)
        elif op == "rename_label":
            new = (body.get("new") or "").strip()
            if label and new and new != label:
                for gg, ls in real.items():
                    groups[gg] = [new if x == label else x for x in ls]
                for tr in meta["트리"].values():
                    def ren(tree):
                        for i, node in enumerate(tree):
                            if isinstance(node, dict): ren(node.get("kids", []))
                            elif node == label: tree[i] = new
                    ren(tr)
                if label in meta["새라벨"]:
                    meta["새라벨"][new] = meta["새라벨"].pop(label)
                rename_in_tags(label, new)
        elif op == "delete_label":
            if label:
                for gg, ls in real.items():
                    groups[gg] = [x for x in ls if x != label]
                for tr in meta["트리"].values():
                    _tree_remove_label(tr, label)
                meta["새라벨"].pop(label, None)
                rename_in_tags(label, None)
        elif op == "move_label":
            if label and g in real and g not in meta["고정"]:
                for gg, ls in real.items():
                    groups[gg] = [x for x in ls if x != label]
                for tr in meta["트리"].values():
                    _tree_remove_label(tr, label)
                groups[g].append(label)
                if parent:
                    node = _tree_find(meta["트리"].setdefault(g, []), parent)
                    if node is not None:
                        node.setdefault("kids", []).append(label)
        elif op == "add_group":
            if g and g not in groups and not g.startswith("_"):
                groups[g] = []
        elif op == "rename_group":
            new = (body.get("new") or "").strip()
            if g in real and new and new not in groups and not new.startswith("_"):
                groups = {(new if k == g else k): v for k, v in groups.items()}
                meta = label_meta(groups)
                if g in meta["트리"]:
                    meta["트리"][new] = meta["트리"].pop(g)
                meta["고정"] = [new if x == g else x for x in meta["고정"]]
                for v in meta["새라벨"].values():
                    if v.get("group") == g: v["group"] = new
        elif op == "delete_group":
            if g in real and g not in meta["고정"] and not real[g]:
                groups.pop(g, None); meta["트리"].pop(g, None)
        elif op == "reorder_groups":
            order = [x for x in (body.get("order") or []) if x in real]
            rest = [x for x in real if x not in order]
            new_groups = {k: groups[k] for k in order + rest}
            new_groups[LABEL_META_KEY] = meta
            groups = new_groups
        elif op == "add_subgroup":
            name = (body.get("name") or "").strip()
            if g in real and name and name not in _tree_names(meta["트리"].setdefault(g, [])):
                tree = meta["트리"][g]
                node = _tree_find(tree, parent) if parent else None
                (node.setdefault("kids", []) if node is not None else tree).append({"name": name, "kids": []})
        elif op == "rename_subgroup":
            name = (body.get("name") or "").strip(); new = (body.get("new") or "").strip()
            node = _tree_find(meta["트리"].get(g, []), name) if g in real else None
            if node is not None and new:
                node["name"] = new
        elif op == "delete_subgroup":
            name = (body.get("name") or "").strip()
            def lift(tree):
                for i, node in enumerate(tree):
                    if isinstance(node, dict):
                        if node.get("name") == name:
                            tree[i:i + 1] = node.get("kids", []); return True
                        if lift(node.get("kids", [])): return True
                return False
            if g in real: lift(meta["트리"].setdefault(g, []))
        elif op == "forget_new":
            meta["새라벨"] = {}
        save_json(LABELS_PATH, groups)
    return groups
TEXTS_PATH = os.path.join(BASE, "text_index.json")
_lock = threading.Lock()
_texts_cache = None
_refreshing = threading.Event()

# 요약/전문번역 (claude 명령줄 = 구독 토큰 사용, API 키 불필요)
GEN_DIR = os.path.join(os.path.dirname(ARCHIVE), "번역")
_jobs = {}  # (파일명, 종류) -> {"status": "running"|"error", "error": str}
_gen_sem = threading.BoundedSemaphore(5)  # 동시 생성 3개까지, 나머지는 자동 대기
_map_sem = threading.BoundedSemaphore(1)  # 맵은 한 번에 하나 (OpenAlex 속도 제한 보호)

def paper_header(name):
    """'[저널약어] (연도), 제목' - 요약/번역 첫 줄용."""
    with _lock:
        tags = load_json(TAGS_PATH, {})
    meta = parse_name(name)
    title = tags.get(name, {}).get("title") or meta["title"]
    return "[{}] ({}), {}".format(meta["journal"] or "?", meta["year"] or "?", title)


def build_prompt(kind, header):
    if kind == "summary":
        return (
            "당신은 기계가공(Machining)·재료(Material) 분야 학술 논문을 한국어로 상세하게 "
            "분석·요약하는 '전문 논문 분석가'다. 아래 논문 전문을 읽고 마크다운 요약을 작성하라.\n\n"
            "첫 줄은 반드시 다음 제목으로 시작하라:\n"
            "# (요약) " + header + "\n\n"
            "이후 섹션 구성:\n"
            "## 한줄 요약 - 무엇을 했고 무엇을 발견했는지 2~3문장\n"
            "## 연구 배경과 목적 - 배경, 필요성, 기존 연구와의 차별점을 상세하게 해설\n"
            "## 실험/해석 설정 - 장비, 재료, 공정 조건, 측정 방법을 구체적 수치까지 누락 없이\n"
            "## 결과 및 고찰 - 실험 데이터와 그래프가 의미하는 바, 주요 발견 사항을 길고 "
            "심도 있게 서술 (구체적 수치 포함)\n"
            "## 결론 - 저자들의 결론\n"
            "## 한계 및 시사점 - 한계와 후속 연구 관점\n"
            "## 그림·표 설명 - 논문의 모든 그림(Fig.)과 표(Table)의 캡션을 순서대로 번역해 나열 "
            "(형식: **Fig. 1** - 번역된 캡션). 원문 PDF를 옆에 두고 대조하는 용도이므로 하나도 빠뜨리지 마라.\n\n"
            "규칙:\n"
            "- 답변 길이에 제한을 두지 말고 최대한 상세하고 풍부하게 작성하라.\n"
            "- 표준 한국어 기술 용어를 사용하고(예: feed rate → 이송 속도, microstructure → 미세 조직, surface integrity → 표면 무결성, "
            "thermoplastic instability(금속) → 열소성 불안정, hard turning → 하드 터닝, uncut chip thickness → 미절삭 칩 두께, flank face → 여유면, deflection → 편향), "
            "원문이 구별해 쓴 용어는 한국어도 구별하라(orthogonal cutting → 직교 절삭, 2D·two-dimensional cutting → 2차원 절삭; work hardening → 가공 경화, strain hardening → 변형 경화). "
            "중요 용어는 첫 등장 시 영어를 병기하라 (예: 구성인선(built-up edge, BUE)).\n"
            "- 단순 직역이 아니라 논문의 논리를 파악한 자연스럽고 격식 있는 학술 문체로 쓰라.\n"
            "- 요약 외 다른 말(인사말, 마무리 질문)은 절대 하지 마라.\n\n=== 논문 전문 ===\n"
        )
    return (
        "당신은 기계가공(Machining)·재료(Material) 분야 학술 논문을 정확하고 전문적으로 "
        "번역하는 '전문 논문 번역가'다. 아래 논문 전문을 한국어로 번역하라.\n\n"
        "첫 줄은 반드시 다음 제목으로 시작하라:\n"
        "# (전문번역) " + header + "\n\n"
        "규칙:\n"
        "- 초록(Abstract)부터 결론(Conclusion)까지 단 한 문장도 누락하거나 요약하지 말고 "
        "전체를 순서대로 번역하라. 이것이 최우선 과제다.\n"
        "- 섹션 제목은 마크다운 제목(##)으로, 수식과 그림/표 번호는 원문 그대로 유지하라.\n"
        "- 표준 한국어 기술 용어를 사용하고(예: feed rate → 이송 속도, microstructure → 미세 조직, surface integrity → 표면 무결성, "
        "thermoplastic instability(금속) → 열소성 불안정, hard turning → 하드 터닝, uncut chip thickness → 미절삭 칩 두께, flank face → 여유면, deflection → 편향), "
        "원문이 구별해 쓴 용어는 한국어도 구별하라(orthogonal cutting → 직교 절삭, 2D·two-dimensional cutting → 2차원 절삭; work hardening → 가공 경화, strain hardening → 변형 경화). "
        "전문용어는 첫 등장 시 영어를 병기하라 (예: 구성인선(built-up edge, BUE)).\n"
        "- 단순 직역이 아니라 문장 간 논리적 흐름이 자연스러운 격식 있는 학술 문체로 쓰라.\n"
        "- 그림/표 캡션도 빠짐없이 번역하라. 추출된 본문 중간에 섞여 있는 캡션은 "
        "'**Fig. N** - 번역문' 형태의 별도 문단으로 정리하고, 문서 맨 끝에 '## 그림·표 설명' "
        "섹션으로 모든 캡션 번역을 한 번 더 모아 정리하라.\n"
        "- 참고문헌 목록은 번역하지 말고 '(참고문헌 생략)'으로 대체하라.\n"
        "- 번역 외 다른 말은 절대 하지 마라.\n\n=== 논문 전문 ===\n"
    )


MAPS_DIR = os.path.join(os.path.dirname(ARCHIVE), "관련맵")


def gen_path(name, kind):
    stem = os.path.splitext(name)[0]
    if kind == "map":
        return os.path.join(MAPS_DIR, stem + ".map.json")
    return os.path.join(GEN_DIR, "{}.{}.md".format(stem, "요약" if kind == "summary" else "번역"))


def _registry_path():
    """레지스트리에 저장된 사용자·시스템 PATH (지금 프로세스가 물려받은 PATH 와 다를 수 있다).
    서버가 켜진 뒤에 Claude Code 를 설치하면 새 PATH 는 이 프로세스 환경에 반영되지 않으므로 여기서 다시 읽는다."""
    if os.name != "nt":
        return ""
    out = []
    try:
        import winreg
        for root, key in ((winreg.HKEY_CURRENT_USER, r"Environment"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(root, key) as k:
                    v, _ = winreg.QueryValueEx(k, "Path")
                    out.append(os.path.expandvars(v))
            except OSError:
                pass
    except Exception:
        pass
    return os.pathsep.join(out)


def find_claude():
    """claude 실행 파일 경로. 순서: 지금 PATH → Claude Code 가 설치하는 알려진 폴더 → 레지스트리의 최신 PATH.
    서버 실행 중에 Claude Code 를 설치해도 재시작 없이 찾도록 매번 다시 찾는다 (포터블판 사용자 보고, 2026-09-15)."""
    names = ("claude", "claude.cmd", "claude.exe")
    for c in names:
        p = shutil.which(c)
        if p:
            return p
    if os.name == "nt":
        home = os.path.expanduser("~")
        known = [os.path.join(home, ".local", "bin"),                                   # 네이티브 설치판
                 os.path.join(os.environ.get("APPDATA", ""), "npm"),                    # npm -g 설치판
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "claude")]
        extra = os.pathsep.join(d for d in known if d and os.path.isdir(d))
        for path in (extra, _registry_path()):
            if not path:
                continue
            for c in names:
                p = shutil.which(c, path=path)
                if p:
                    return p
    return None


CLAUDE_MISSING_MSG = ("Claude Code 가 설치되어 있지 않거나 claude 명령을 찾을 수 없습니다. "
                      "https://claude.com/claude-code 에서 설치한 뒤 터미널에서 claude → /login 으로 로그인하세요. 설치 후 재시작은 필요 없습니다")


def is_review_paper(title, labels=()):
    """리뷰/총설 논문인가: 라벨 'Review' 또는 제목(review·survey·advances in·…). 요약 프롬프트·홈 목록·탐색이 같이 쓴다."""
    import mapper
    return "Review" in (labels or ()) or mapper.is_review_title(title)


def _no_window():
    """콘솔 창이 뜨지 않게 하는 subprocess 옵션 (Windows 전용).
    이걸 주지 않으면 claude 를 부를 때마다 검은 cmd 창이 떠서 사용자의 타이핑을 가로챈다."""
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kw["startupinfo"] = si
        except Exception:
            pass
    return kw


CLAUDE_OWN_DIR = os.path.join(os.path.expanduser("~"), ".claude-athenaeum")   # 「Athenaeum 전용 계정」 을 켜면 쓰는 로그인·설정 폴더


def claude_config_dir():
    """Athenaeum 전용 Claude 계정 폴더(설정.json 의 claude_config_dir). 비어 있으면 '' = 이 PC 의 기본 claude 로그인(%USERPROFILE%\\.claude)을 쓴다.
    사용자(2026-10-08): '주로 쓰는 계정에 연동하니 토큰이 빨리 단다 — Athenaeum 만 따로 다른 계정으로'. Claude Code 는 환경 변수 CLAUDE_CONFIG_DIR 로 로그인·설정 폴더를 바꿀 수 있다 —
    Athenaeum 이 claude 를 부를 때만 그 폴더를 주면 터미널의 claude 는 주 계정 그대로다. 로그인은 ⚙ 환경설정 → Claude 「로그인 창 열기」(/api/claude_login) 에서 한 번."""
    import mapper
    return str(mapper.settings().get("claude_config_dir") or "").strip()


_SESSION_ENV_KEEP = {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH"}


def session_env_names(env=None):
    """이 프로세스가 Claude Code·Claude 데스크톱 앱의 세션에서 띄워졌을 때 물려받는 환경 변수의 이름들(값은 보지 않는다)"""
    env = os.environ if env is None else env
    if not (env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT") or env.get("CLAUDE_CODE_SESSION_ID")):
        return []
    return sorted(k for k in env if k.upper().startswith(("CLAUDE", "MCP_")) and k.upper() not in _SESSION_ENV_KEEP)


def claude_env():
    """claude 를 부를 때의 환경 변수(언제나 dict).
    ① 전용 계정 폴더가 있으면 CLAUDE_CONFIG_DIR 을 얹는다.
    ② claude.ai 커넥터를 끈다(ENABLE_CLAUDEAI_MCP_SERVERS=false) — Athenaeum 은 커넥터를 쓰지 않는데, 계정에 연결된 커넥터들의
       도구 설명이 요청에 같이 실리면 호출마다 10만 토큰이 더 든다(2026-11-26 재 봄: 논문 고르기 호출 6.9만 → 17.7만, 캐시도 깨진다).
    ③ 서버가 Claude Code·데스크톱 앱의 세션에서 띄워졌으면(Claude 가 재시작 도구로 켠 서버가 그랬다) 그 세션의 변수(CLAUDECODE · CLAUDE_CODE_* · MCP_* …)를 뺀다 —
       그 변수들이 있으면 claude 가 데스크톱 앱의 일부처럼 굴어 커넥터를 붙인다. 사용자가 일부러 둔 변수(CLAUDE_CONFIG_DIR · CLAUDE_CODE_GIT_BASH_PATH)와 세션 밖의 환경은 건드리지 않는다.
    ④ 대화 기록을 디스크에 남기지 않는다(CLAUDE_CODE_SKIP_PROMPT_HISTORY=1) — claude -p 는 부를 때마다 기록(jsonl)을 설정 폴더의 projects 에 쌓는데
       Athenaeum 은 세션을 이어 가지 않아 다시 열 일이 없다(2026-12-26: 두 달 반에 15,372개 6.1GB). 옵션 --no-session-persistence 는 모르는 옵션이면 옛 CLI 가 오류로 끝나 쓰지 않는다."""
    env = dict(os.environ)
    for k in session_env_names(env):
        env.pop(k, None)
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    env["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] = "1"
    d = claude_config_dir()
    if d:
        env["CLAUDE_CONFIG_DIR"] = d
    return env


def claude_logged_in(d=None):
    """전용 폴더에 로그인되어 있나(.credentials.json 이 있나). 기본 로그인은 보지 않는다."""
    d = d or claude_config_dir()
    return bool(d) and os.path.isfile(os.path.join(d, ".credentials.json"))


def claude_cwd():
    """Claude 를 부를 때의 작업 폴더 — 프로그램 밖의 빈 폴더.
    저장소 안(paper-search)에서 부르면 Claude Code 가 위쪽 폴더의 CLAUDE.md(개발 안내)와 그 폴더의 메모리를 호출마다 같이 읽는다.
    재 보니(2026-10-01) 호출 한 번에 2만 2천 토큰이 더 들었고, 요약·번역·대화에 개발 지시가 섞여 들어가고 있었다."""
    d = os.path.join(tempfile.gettempdir(), "athenaeum_claude")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return None
    return d


def _claude_kw():
    """claude 를 부르는 subprocess 옵션: 창 없이 + 빈 작업 폴더에서 (+ 전용 계정 폴더가 있으면 CLAUDE_CONFIG_DIR)."""
    kw = dict(_no_window(), cwd=claude_cwd())
    env = claude_env()
    if env:
        kw["env"] = env
    return kw


# ---------- AI 엔진: Claude Code(기본) 또는 Codex CLI(ChatGPT 구독) ----------
# 2026-11-02 사용자: '지피티 구독만 있는 사람들도 쓸 수 있게 바꿔줘'. Claude 를 부르는 길(claude_run·claude_text·ask_claude_json·_claude·classify)이
# 여기서 갈린다 — 모듈들은 그 함수를 주입받아 쓰므로 모듈 코드는 그대로다. Codex CLI 는 OpenAI 의 공식 명령줄 도구(codex exec = 비대화형, ChatGPT 로그인 = 구독 사용량).
# 설정.json: engine(claude|codex) · codex_path · codex_model · codex_model_fast · codex_home(전용 ChatGPT 계정 폴더 = CODEX_HOME).
ENGINES = {"claude": "Claude Code (Claude 구독)", "codex": "Codex CLI (ChatGPT 구독)"}
CODEX_OWN_DIR = os.path.join(os.path.expanduser("~"), ".codex-athenaeum")
CODEX_DEFAULT_MODEL = "gpt-6.1-sol"     # 긴 글·반복 작업용 (2026-11 의 이름 — 바뀌면 ⚙ 환경설정 → AI 에서 적는다)
CODEX_DEFAULT_FAST = "gpt-6-luna"       # 가벼운 호출(라벨·개념 뽑기·대목 이름표·되풀이 판정)
CODEX_INSTALL_CMD = "winget install --id OpenAI.Codex -e --accept-source-agreements --accept-package-agreements"
CODEX_MISSING_MSG = ("Codex CLI 가 설치되어 있지 않거나 codex 명령을 찾을 수 없습니다. PowerShell 에서 " + CODEX_INSTALL_CMD +
                     " 로 설치하고 codex login 으로 ChatGPT 계정에 로그인하세요 (⚙ 환경설정 → AI 의 단추로도 됩니다). 설치 후 재시작은 필요 없습니다")


def engine():
    """지금 쓰는 엔진 이름: 'claude' | 'codex' (설정.json 의 engine, 없거나 모르는 값이면 claude)."""
    import mapper
    e = str(mapper.settings().get("engine") or "claude").strip().lower()
    return e if e in ENGINES else "claude"


def engine_label():
    return "GPT" if engine() == "codex" else "Claude"


def find_codex():
    """codex 실행 파일 경로: 설정의 codex_path → PATH → winget 링크 폴더·npm 전역·paper-search\\tools\\codex → 레지스트리의 최신 PATH. 매번 다시 찾는다(설치 직후에도 재시작 없이)."""
    import mapper
    p = str(mapper.settings().get("codex_path") or "").strip()
    if p and os.path.isfile(p):
        return p
    names = ("codex", "codex.exe", "codex.cmd")
    for c in names:
        p = shutil.which(c)
        if p:
            return p
    if os.name == "nt":
        known = [os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),   # winget install OpenAI.Codex
                 os.path.join(os.environ.get("APPDATA", ""), "npm"),                                 # npm install -g @openai/codex
                 os.path.join(BASE, "tools", "codex")]                                              # 폴더에 둔 실행 파일
        extra = os.pathsep.join(d for d in known if d and os.path.isdir(d))
        for path in (extra, _registry_path()):
            if not path:
                continue
            for c in names:
                p = shutil.which(c, path=path)
                if p:
                    return p
    return None


def engine_exe():
    return find_codex() if engine() == "codex" else find_claude()


def engine_missing_msg():
    return CODEX_MISSING_MSG if engine() == "codex" else CLAUDE_MISSING_MSG


def codex_home():
    """Athenaeum 전용 ChatGPT 계정 폴더(설정.json 의 codex_home = CODEX_HOME). 비어 있으면 이 PC 의 기본 로그인(~\\.codex)."""
    import mapper
    return str(mapper.settings().get("codex_home") or "").strip()


def codex_env():
    env = dict(os.environ)
    d = codex_home()
    if d:
        env["CODEX_HOME"] = d
    return env


_CODEX_LOGIN = {"t": 0.0, "ok": None, "home": None}
_CODEX_VER = {}


def codex_logged_in(force=False):
    """`codex login status` 의 종료 코드(0 = 로그인됨). 프로세스를 띄우므로 60초 동안 기억한다. 못 돌리면 auth.json 흔적으로 본다(내용은 읽지 않는다)."""
    exe = find_codex()
    if not exe:
        return False
    home = codex_home()
    if not force and _CODEX_LOGIN["ok"] is not None and _CODEX_LOGIN["home"] == home and time.time() - _CODEX_LOGIN["t"] < 60:
        return _CODEX_LOGIN["ok"]
    try:
        r = subprocess.run([exe, "login", "status"], capture_output=True, timeout=40, env=codex_env(), cwd=claude_cwd(), **_no_window())
        ok = r.returncode == 0
    except Exception:
        ok = os.path.isfile(os.path.join(home or os.path.join(os.path.expanduser("~"), ".codex"), "auth.json"))
    _CODEX_LOGIN.update(t=time.time(), ok=ok, home=home)
    return ok


def codex_version(exe=None):
    exe = exe or find_codex()
    if not exe:
        return ""
    if exe not in _CODEX_VER:
        try:
            r = subprocess.run([exe, "--version"], capture_output=True, timeout=30, env=codex_env(), cwd=claude_cwd(), **_no_window())
            _CODEX_VER[exe] = ((r.stdout or r.stderr).decode("utf-8", "replace").strip().splitlines() or [""])[0][:60]
        except Exception:
            _CODEX_VER[exe] = ""
    return _CODEX_VER[exe]


def codex_models():
    import mapper
    s = mapper.settings()
    return (str(s.get("codex_model") or CODEX_DEFAULT_MODEL).strip() or CODEX_DEFAULT_MODEL,
            str(s.get("codex_model_fast") or CODEX_DEFAULT_FAST).strip() or CODEX_DEFAULT_FAST)


_CODEX_EFFORT_CAP = {}   # 모델 → CLI 가 받지 않은 노력 대신 쓸 것 (한 번 거절되면 그 뒤로는 바로 그것으로)


def _codex_model(model, effort):
    """Claude 의 별칭(opus·sonnet·fable)과 노력(None·high·xhigh·max)을 Codex 의 모델·추론 노력으로.
    sonnet(빠름) → 가벼운 모델·medium, 그 밖 → 큰 모델에 보통 medium · 엑스트라 high · 최대 xhigh."""
    main, fast = codex_models()
    if model in ("sonnet", "haiku"):
        return fast, _CODEX_EFFORT_CAP.get(fast) or "medium"
    eff = {"max": "xhigh", "xhigh": "high", "high": "medium", "medium": "medium", "low": "low"}.get(effort or "", "medium")
    return main, _CODEX_EFFORT_CAP.get(main) or eff


def _codex_prompt(prompt, system, tools, add_dirs, images):
    """Codex 에 보낼 글: 배경(시스템 프롬프트 대신 맨 앞 — 같은 배경은 OpenAI 쪽 접두 캐시에 걸린다) + 실행 조건 + 물음."""
    head = []
    if system:
        head.append(system.rstrip() + "\n\n")
    note = []
    if tools == "":
        note.append("명령이나 도구를 실행하지 말고 글로만 답한다.")
    elif tools and add_dirs:
        note.append("파일은 다음 폴더 안에서만 읽는다: " + " / ".join(add_dirs) + ". 파일을 고치거나 만들지 않는다.")
    if images:
        note.append("그림 %d장이 이 메시지에 첨부되어 있다 — 아래 목록의 차례와 같다(첫 그림 = 목록의 첫 줄). 'Read 도구로 열어 본다' 는 말은 첨부된 그림을 보는 것으로 읽는다." % len(images))
    if note:
        head.append("[실행 조건] " + " ".join(note) + "\n\n")
    return "".join(head) + prompt


def _codex_parse(out):
    """codex exec --json 의 JSON Lines → 마지막 agent_message 글 · 오류 · 토큰(turn.completed 의 usage) · 도구 호출 수."""
    text, err, usage, turns, model = "", "", None, 1, ""
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = str(ev.get("type") or "")
        if t == "item.completed":
            it = ev.get("item") or {}
            if it.get("type") == "agent_message" and (it.get("text") or "").strip():
                text = str(it["text"]).strip()
            elif it.get("type") in ("command_execution", "mcp_tool_call", "web_search", "file_change"):
                turns += 1
        elif t == "turn.completed":
            usage = ev.get("usage") or usage
        elif t in ("turn.failed", "error"):
            e = ev.get("error") or ev.get("message") or ""
            err = (e.get("message") if isinstance(e, dict) else str(e)) or err
        elif t == "thread.started":
            model = str(ev.get("model") or model)
    if not text and out.strip() and not out.strip().startswith("{"):
        text = out.strip()   # 옛 CLI 가 JSON 없이 글만 찍었을 때
    tok = None
    if isinstance(usage, dict):
        cached = int(usage.get("cached_input_tokens") or 0)
        tin = int(usage.get("input_tokens") or 0)
        total = tin if tin >= cached else tin + cached   # input_tokens 가 캐시를 포함하는지 문서에 없다 — 캐시가 더 크면 더한다
        if total:
            tok = {"in": total, "cached": cached, "out": int(usage.get("output_tokens") or 0)}
    return {"text": text, "error": err, "tok": tok, "turns": turns, "model": model}


def codex_run(prompt, timeout=600, model="opus", effort=None, tools=None, cwd=None, add_dirs=(), system=None, job=None, images=()):
    """codex exec 로 물어 claude_run 과 같은 꼴 {text, model, turns, tok} 를 돌려준다(실패하면 None, 이유는 claude_error()).
    - 읽기 전용 샌드박스(-s read-only), 빈 작업 폴더(-C), 깃 저장소 검사 생략, 세션 파일 남기지 않음(--ephemeral), 웹 검색 끔.
    - tools="" 면 '명령을 실행하지 말라' 고 글에 적고(Codex 는 도구를 끄는 옵션이 없다), add_dirs 는 읽을 폴더로 적어 준다(샌드박스는 디스크 전체 읽기 허용).
    - images 는 -i 로 첨부한다(그림 색인·수식 색인·도식의 참고 그림) — Claude 의 Read 도구 자리.
    - 노력(model_reasoning_effort)을 CLI 가 받지 않으면 medium 으로 한 번 다시 하고 그 모델은 그 뒤로 medium 으로 둔다."""
    exe = find_codex()
    if not exe:
        return None
    m, eff = _codex_model(model, effort)
    text = _codex_prompt(prompt, system, tools, add_dirs, images)
    workdir = cwd or claude_cwd()

    def args_for(e):
        a = [exe, "exec", "--json", "--skip-git-repo-check", "--ephemeral", "--color", "never", "-s", "read-only", "-C", workdir, "-m", m,
             "-c", 'model_reasoning_effort="%s"' % e, "-c", 'web_search="disabled"', "-c", "hide_agent_reasoning=true"]
        for im in images or ():
            a += ["-i", im]
        return a + ["-"]
    kw = dict(_no_window(), cwd=workdir, env=codex_env())
    try:
        rc, out, err = _claude_proc(args_for(eff), text.encode("utf-8"), timeout, kw, job)
        if job and claude_cancelled(job):
            return {"cancelled": True, "text": ""}
        if rc != 0 and eff != "medium" and re.search(r"reasoning|effort", (err + out).lower()):
            _CODEX_EFFORT_CAP[m] = "medium"
            rc, out, err = _claude_proc(args_for("medium"), text.encode("utf-8"), timeout, kw, job)
            if job and claude_cancelled(job):
                return {"cancelled": True, "text": ""}
        res = _codex_parse(out)
        _note_claude(rc if not res["error"] else 1, res["text"] or out, (res["error"] + " " + err).strip())
        if not res["text"] or (rc != 0 and not res["text"]):
            return None
        return {"text": res["text"], "model": res["model"] or m, "turns": res["turns"], "tok": res["tok"]}
    except Exception:
        return None


# 오해하기 쉬운 라벨의 정의·금지 조건 (분류 정확도의 핵심)
LABEL_NOTES = {
    "Review": "기존 연구를 종합·정리하는 리뷰/총설 논문일 때만. 일반 연구 논문에는 절대 붙이지 않음",
    "Ductile-brittle transition": "취성 재료(Si, 세라믹, ZnSe 등)가 연성 모드로 가공되는 전이를 실제로 다룰 때만. 연성 금속의 유동 모드 전이(laminar→sinuous 등)는 절대 아님",
    "Sinuous flow": "연성 금속 절삭에서 sinuous/folding 유동을 다룰 때",
    "Difficult-to-cut": "난삭성 자체가 논문의 주제일 때만",
    "In-situ": "가공 중 실시간 관찰을 실제로 수행했을 때만",
    "Thermal effect": "온도·열이 핵심 변수/측정 대상일 때만, 단순 언급 제외",
    "Silicon": "실리콘을 실제 가공/해석했을 때만, 비교 언급 제외",
    "FEM": "유한요소해석을 실제 수행했을 때만",
    "Molecular dynamics": "MD 시뮬레이션을 실제 수행했을 때만",
    "Analytical model": "수식 기반 해석 모델을 실제 제시/사용했을 때만",
    "Single crystal": "실험/해석 시편이 단결정일 때",
    "Polycrystal": "다결정 시편의 결정립 효과를 다룰 때",
}


CLAUDE_STATE = {"err": "", "t": 0}   # 마지막 Claude 호출 실패 이유 (로그인 만료·한도). 성공하면 지워진다

# ---------- 구독 사용량 (2026-11-26, 사용자: 'Fable 써도 돼. 근데 사용량 리밋 얼마나 남아있는진 확인하며 쓰고 싶다') ----------
# claude -p 를 stream-json 으로 부르면 호출마다 rate_limit_event 가 한 줄 온다 — 창(주간 등)마다 쓴 비율(utilization 0~1)과 풀리는 시각.
# 따로 물어보는 길은 없다(호출을 해야 온다): 마지막 호출이 알려 준 값을 기억해 두고(파일에도 — 서버를 다시 켠 뒤에도 보이게) 화면이 GET /api/claude_usage 로 읽는다.
# 창의 이름은 CLI 가 주는 그대로다. 2026-11-26 에 본 것: 모든 모델에 seven_day, Fable 호출에는 seven_day_overage_included 가 하나 더 온다(무엇의 한도인지는 문서로 확인하지 못했다 — 이름을 그대로 둔다).
CLAUDE_USAGE = {"t": 0, "model": "", "windows": {}, "dir": None, "loaded": False}
_USAGE_LOCK = threading.Lock()
_USAGE_NAMES = {"five_hour": "5시간", "seven_day": "주간", "seven_day_opus": "Opus 주간", "seven_day_sonnet": "Sonnet 주간", "seven_day_overage_included": "Fable 쪽 주간"}
_USAGE_ORDER = ["seven_day", "seven_day_overage_included", "seven_day_opus", "seven_day_sonnet", "five_hour"]


def _usage_path():
    return os.path.join(tempfile.gettempdir(), "athenaeum_claude_usage.json")


def _usage_load():
    if CLAUDE_USAGE["loaded"]:
        return
    CLAUDE_USAGE["loaded"] = True
    try:
        d = json.load(io.open(_usage_path(), encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("windows"), dict) and (d.get("dir") or "") == (claude_config_dir() or ""):
            CLAUDE_USAGE.update(t=d.get("t") or 0, model=d.get("model") or "", windows=d["windows"], dir=d.get("dir") or "")
    except Exception:
        pass


def _usage_note(info, model=""):
    """rate_limit_event 의 rate_limit_info → CLAUDE_USAGE. 창마다 {util, resets, status, t, model}"""
    if not isinstance(info, dict):
        return
    wins = {}
    uw = info.get("unifiedWindows")
    if isinstance(uw, dict):
        for k, v in uw.items():
            if isinstance(v, dict):
                wins[str(k)] = {"util": v.get("utilization"), "resets": v.get("resetsAt"), "status": str(v.get("status") or "")}
    k = info.get("rateLimitType")
    if k and str(k) not in wins:
        wins[str(k)] = {"util": info.get("utilization"), "resets": info.get("resetsAt"), "status": str(info.get("status") or "")}
    if not wins:
        return
    now = time.time()
    with _USAGE_LOCK:
        _usage_load()
        cur = dict(CLAUDE_USAGE.get("windows") or {}) if (CLAUDE_USAGE.get("dir") or "") == (claude_config_dir() or "") else {}
        for k, v in wins.items():
            v["t"], v["model"] = now, model
            cur[k] = v
        for k in [k for k, v in cur.items() if isinstance(v.get("resets"), (int, float)) and v["resets"] < now - 60]:   # 이미 풀린 창의 옛 값
            cur.pop(k, None)
        CLAUDE_USAGE.update(t=now, model=model, windows=cur, dir=claude_config_dir() or "")
        try:
            tmp = _usage_path() + ".%d.tmp" % os.getpid()
            with io.open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"t": now, "model": model, "windows": cur, "dir": CLAUDE_USAGE["dir"]}, fh, ensure_ascii=False)
            os.replace(tmp, _usage_path())
        except Exception:
            pass


def claude_usage():
    """마지막 Claude 호출이 알려 준 구독 사용량 → {t, model, windows: [{key, name, used(0~100 또는 None), resets, status, t, model}]}. 아직 모르면 windows 가 빈다.
    used 는 그 창에서 쓴 비율(%)이다 — 남은 것은 100 에서 뺀 값. 값은 마지막 호출 때의 것이라 t(그때)를 같이 준다."""
    with _USAGE_LOCK:
        _usage_load()
        now = time.time()
        wins = CLAUDE_USAGE.get("windows") or {}
        out = []
        for k in _USAGE_ORDER + sorted(x for x in wins if x not in _USAGE_ORDER):
            v = wins.get(k)
            if not isinstance(v, dict):
                continue
            if isinstance(v.get("resets"), (int, float)) and v["resets"] < now:
                continue
            u = v.get("util")
            out.append({"key": k, "name": _USAGE_NAMES.get(k, k), "used": round(float(u) * 100) if isinstance(u, (int, float)) else None, "resets": v.get("resets"),
                        "status": v.get("status") or "", "t": v.get("t") or 0, "model": v.get("model") or ""})
        return {"t": CLAUDE_USAGE.get("t") or 0, "model": CLAUDE_USAGE.get("model") or "", "windows": out}


def _claude_stream(out):
    """claude -p 의 출력 → (결과 dict, rate_limit_info 또는 None). stream-json(줄마다 JSON 하나)과 옛 json(한 덩이) 둘 다 읽는다."""
    res, rl = None, None
    for ln in (out or "").splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        t = d.get("type")
        if t == "result":
            res = d
        elif t == "rate_limit_event" and isinstance(d.get("rate_limit_info"), dict):
            rl = d["rate_limit_info"]
        elif res is None and t is None and ("result" in d or "is_error" in d):   # 옛 CLI 의 한 줄 JSON
            res = d
    if res is None:
        try:
            res = json.loads(out[out.index("{"):out.rindex("}") + 1])
        except (ValueError, AttributeError):
            res = {}
        if not isinstance(res, dict):
            res = {}
    return res, rl


def _note_claude(rc, out, err=""):
    """AI 호출(claude -p · codex exec) 결과를 보고 문제를 기억한다. 조용히 None 을 돌려주던 호출들이 '왜 안 됐는지' 알릴 수 있게. 엔진에 맞는 안내문."""
    low = ((out or "") + " " + (err or "")).lower()
    if rc == 0 and (out or "").strip() and "failed to authenticate" not in low:
        CLAUDE_STATE.update(err="", t=time.time())
        return
    if engine() == "codex":
        if "not logged in" in low or "login" in low or "unauthorized" in low or "401" in low or "authenticat" in low:
            msg = ("Athenaeum 전용 ChatGPT 계정 폴더에 로그인되어 있지 않거나 만료됐습니다 — ⚙ 환경설정 → AI 「로그인 창 열기」 (codex login)" if codex_home()
                   else "Codex 에 로그인되어 있지 않거나 만료됐습니다 — ⚙ 환경설정 → AI 「로그인 창 열기」 또는 PowerShell 에서 codex login")
        elif "usage limit" in low or "rate limit" in low or "limit reached" in low or "too many requests" in low or "429" in low or "quota" in low:
            msg = "ChatGPT 구독의 Codex 사용량 한도에 걸렸습니다 — 한도는 5시간·주 단위로 풀립니다. 잠시 뒤 다시 시도하세요"
        elif "model" in low and ("not found" in low or "unsupported" in low or "not available" in low or "does not exist" in low or "invalid" in low or "unknown" in low):
            msg = "모델 이름을 Codex 가 받지 않았습니다(지금 %s · %s) — ⚙ 환경설정 → AI 의 GPT 모델 이름을 확인하세요" % codex_models()
        else:
            msg = "GPT(Codex) 호출 실패: " + ((err or out or "응답 없음").strip()[:160])
        CLAUDE_STATE.update(err=msg, t=time.time())
        return
    if "authenticate" in low or "oauth" in low or "/login" in low or "not logged in" in low:
        msg = ("Athenaeum 전용 Claude 계정 폴더에 로그인되어 있지 않거나 만료됐습니다 — ⚙ 환경설정 → AI 「로그인 창 열기」 에서 /login" if claude_config_dir()
               else "Claude Code 로그인이 만료됐습니다 — 터미널에서 claude 를 실행하고 /login 으로 다시 로그인하세요")
    elif "safeguards flagged" in low or "safeguard" in low and "flagged" in low:
        msg = "Fable 의 안전장치가 이 요청을 받지 않았습니다(정상적인 글도 가끔 걸립니다) — 다른 모델(Opus)로 다시 시도하세요"
    elif "usage limit" in low or "rate limit" in low or "limit reached" in low or re.search(r"(reached|hit) your [a-z0-9 .\-]{0,28}limit", low):
        msg = ("Fable 사용량 한도에 걸렸습니다 — 다른 모델(Opus)로 바꿔 묻거나 한도가 풀린 뒤 다시 시도하세요" if "fable" in low
               else "Claude 구독 사용량 한도에 걸렸습니다 — 잠시 뒤 다시 시도하세요")
    else:
        msg = "Claude 호출 실패: " + ((err or out or "응답 없음").strip()[:120])
    CLAUDE_STATE.update(err=msg, t=time.time())


def claude_error():
    """최근 15분 안의 Claude 호출 문제 (없으면 빈 문자열)."""
    return CLAUDE_STATE["err"] if CLAUDE_STATE["err"] and time.time() - CLAUDE_STATE["t"] < 900 else ""


def ask_claude_json(prompt, timeout=240, model="opus", effort=None):
    """claude -p 로 질문하고 JSON 객체 하나를 파싱해 돌려준다. 실패하면 None (이유는 claude_error()).
    effort = low·medium·high·xhigh·max (CLI 의 --effort; 없으면 기본). 엔진이 Codex 면 codex_run 으로."""
    if engine() == "codex":
        r = codex_run(prompt, timeout=timeout, model=model, effort=effort, tools="")
        m = re.search(r"\{.*\}", (r or {}).get("text") or "", re.S)
        try:
            return json.loads(m.group(0)) if m else None
        except ValueError:
            return None
    exe = find_claude()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-p", "--model", model, "--output-format", "text"] + (["--effort", effort] if effort else []),
                           input=prompt.encode("utf-8"), capture_output=True, timeout=timeout, **_claude_kw())
        out = r.stdout.decode("utf-8", "replace")
        _note_claude(r.returncode, out, r.stderr.decode("utf-8", "replace"))
        m = re.search(r"\{.*\}", out, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception:
        return None


def openalex_search(query, year="", per_page=30):
    """제목+초록 AND 매칭 검색. 결과 노드 목록 반환."""
    import mapper
    q_clean = query.replace(",", " ")
    q_filter = q_clean if re.search(r"\b(AND|OR|NOT)\b|\"", q_clean) else " AND ".join(q_clean.split())
    filters = ["title_and_abstract.search:" + q_filter]
    if str(year).isdigit():
        filters.append("publication_year:>" + str(int(year) - 1))
    d = mapper._get(mapper.API + "/works", {
        "search": query, "filter": ",".join(filters), "per-page": str(per_page),
        "select": mapper.SELECT + ",abstract_inverted_index,relevance_score"})
    out = []
    for it in d.get("results", []):
        n = mapper._node(it, set(), 0, None)
        n.pop("_refs", None)
        inv = it.get("abstract_inverted_index") or {}
        ws = sorted((p, w) for w, ps in inv.items() for p in ps)
        n["abstract"] = " ".join(w for _, w in ws)[:2500]
        n["rel"] = it.get("relevance_score") or 0
        out.append(n)
    return out, d.get("meta", {}).get("count", 0)


def _boolean_node(it):
    """OpenAlex 검색 결과 하나 → 탐색 결과 노드(인용 관계·초록·관련도 포함)"""
    import mapper
    n = mapper._node(it, set(), 0, None)
    n.pop("_refs", None)
    n["_refs"] = [mapper.wid(x) for x in (it.get("referenced_works") or [])]   # 결과 맵의 인용 관계용 (결과에 실을 때 뺀다)
    inv = it.get("abstract_inverted_index") or {}
    ws = sorted((p, w) for w, ps in inv.items() for p in ps)
    n["abstract"] = " ".join(w for _, w in ws)[:2500]
    n["rel"] = it.get("relevance_score") or 0
    return n


def _abbr_full(abbr):
    """파일 이름의 저널 약어 → 정식 이름(수집설정의 저널약어·기본 우선 저널에서). 모르면 약어 그대로"""
    a = str(abbr or "").upper()
    try:
        for k, v in (load_json(os.path.join(BASE, "수집설정.json"), {}).get("저널약어") or {}).items():
            if str(v).upper() == a:
                return k
    except Exception:
        pass
    for name in _PREF_DEFAULT:    # 기본 우선 저널은 수집과 같은 이니셜 규칙으로 (CIRP Annals → CIRPA, Precision Engineering → PE)
        try:
            if intake.auto_abbrev(name).upper() == a:
                return name
        except Exception:
            pass
    return abbr


def library_scan(plan, merged, limit=30):   # 20 으로 두니 Axinte 2022 리뷰가 22번째라 빠졌다(2026-10-07) — 조회는 결과에 없는 것만 하므로 요청 수는 limit 보다 적다
    """내 서재를 검색 계획의 개념으로 훑어(공부의 훑기와 같은 것 — 번역한 논문의 문장 전체) 그 주제를 말하는 보유 논문을 결과에 더한다.
    학술 DB 검색만으로는 초록이 없는 논문(Elsevier 는 OpenAlex 에 초록이 없다)이나 제목에 검색어가 없는 논문을 못 찾는다 — 사용자 2026-10-07:
    '나노 메트릭·마이크로 메트릭 커팅을 검색했는데 이 분야 핵심인 Axinte 의 리뷰(What micro-mechanical testing can reveal…)와 측방향 칩 흐름 논문을 못 찾아온다'
    (둘 다 서재에 있었다). 결과에 이미 있는 보유 논문은 그대로, 없는 것은 OpenAlex 에서 제목으로 찾아 인용 관계를 붙이고(한 편에 요청 하나), 거기도 없으면 서재 정보만으로(lib:파일).
    → (훑은 논문 수, 더한 논문 수, 이미 결과에 있던 보유 논문 수)"""
    import mapper, study
    concepts = [{"en": c.get("terms") or [], "ko": [], "must": bool(c.get("required"))} for c in plan["concepts"]]
    cands, nfiles, _nsent, _odd = study._scan(concepts)
    with _lock:
        tags = load_json(TAGS_PATH, {})
    have = {mapper.norm_title(n.get("title")) for n in merged.values()}
    tops = pref_file_abbrs()
    added = seen = 0
    for c in cands[:limit]:
        f = c["file"]
        pn = parse_name(f)
        title = (tags.get(f) or {}).get("title") or pn["title"]
        nt = mapper.norm_title(title)
        if nt in have:
            seen += 1
            continue
        node = None
        try:
            node = _boolean_node(mapper.find_seed(title))
        except Exception:
            node = None
        if node is not None and node["id"] in merged:
            seen += 1
            merged[node["id"]]["owned"] = f
            continue
        if node is None:
            try:
                abstract = (extract_abstract_from_pdf(f) or "")[:2500]
            except Exception:
                abstract = ""
            node = {"id": "lib:" + re.sub(r"[^A-Za-z0-9]", "", f)[:60], "doi": "", "title": title, "year": int(pn["year"]) if str(pn.get("year") or "").isdigit() else 0,
                    "author": pn.get("author") or "", "venue": _abbr_full(pn.get("journal")), "cit": 0, "kw": [], "review": mapper.is_review_title(title),
                    "abstract": abstract, "_refs": []}
        node.update(owned=f, tier=0, rel=10 ** 6, lib=True)
        if str(pn.get("journal") or "").upper() in tops:
            node["top"] = True
        merged[node["id"]] = node
        have.add(nt)
        added += 1
    return nfiles, added, seen, [c["file"] for c in cands[:limit]]


# ---------- 서재 인용 이웃 색인 (2026-10-07) ----------
# 사용자: '이 분야 핵심인 Axinte 의 리뷰를 못 찾아온다' → 그 리뷰는 제목·초록에 분야의 검색어가 없어(micro-mechanical testing 으로 자기를 소개) 낱말 검색으로는 못 잡는데,
# 서재의 논문 넷과 인용으로 이어져 있었다. 서재 논문마다 OpenAlex 의 참고문헌·피인용 id 를 한 번 받아 두고(한 편에 요청 2~3번, 새 논문만), 탐색은 주제가 맞는 보유 논문과
# 두 편 이상 이어진 밖의 논문을 후보에 더한다. /api/libnet 은 색인 상태와 '서재가 가장 많이 인용하는데 없는 논문'.
LIBNET_PATH = os.path.join(MAPS_DIR, "서재인용.json")
_libnet = {"building": False, "done": 0, "total": 0, "err": ""}


def libnet_load():
    with _lock:
        return load_json(LIBNET_PATH, None) or {"papers": {}}


def libnet_citers(wid, cap=400):
    import mapper
    out = []
    for page in (1, 2):
        d = mapper._get(mapper.API + "/works", {"filter": "cites:" + wid, "per-page": "200", "page": str(page), "select": "id"})
        res = d.get("results") or []
        out += [mapper.wid(x["id"]) for x in res]
        if len(res) < 200 or len(out) >= cap:
            break
    return out[:cap]


def libnet_build():
    """서재의 새 논문마다 OpenAlex 에서 제목으로 찾아 참고문헌·피인용 id 를 적어 둔다. 배경 스레드(서버 시작·새 논문 수집 뒤). 못 찾은 논문도 적어 다시 묻지 않는다(id 빈 채, 30일 뒤 다시)."""
    if _libnet["building"]:
        return
    _libnet["building"] = True
    _libnet["err"] = ""
    try:
        import mapper
        net = libnet_load()
        papers = net.setdefault("papers", {})
        with _lock:
            tags = load_json(TAGS_PATH, {})
        try:
            files = sorted(f for f in os.listdir(ARCHIVE) if f.lower().endswith(".pdf"))
        except OSError:
            files = []
        todo = [f for f in files if f not in papers or (not papers[f].get("id") and time.time() - papers[f].get("t", 0) > 30 * 86400)]
        _libnet["total"] = len(files)
        _libnet["done"] = len(files) - len(todo)
        for k, f in enumerate(todo):
            title = (tags.get(f) or {}).get("title") or parse_name(f)["title"]
            rec = {"id": "", "refs": [], "citers": [], "t": time.time()}
            try:
                it = mapper.find_seed(title)
                rec["id"] = mapper.wid(it["id"])
                rec["refs"] = [mapper.wid(x) for x in (it.get("referenced_works") or [])]
                rec["citers"] = libnet_citers(rec["id"])
            except mapper.RateLimited as e:
                _libnet["err"] = str(e)[:200]
                break
            except Exception:
                pass
            papers[f] = rec
            _libnet["done"] += 1
            if k % 10 == 9:
                net["t"] = time.time()
                with _lock:
                    save_json(LIBNET_PATH, net)
        net["t"] = time.time()
        with _lock:
            save_json(LIBNET_PATH, net)
    except Exception as e:
        _libnet["err"] = str(e)[:200]
    finally:
        _libnet["building"] = False


def libnet_neighbors(seed_files, min_links=2, limit=40):
    """시드(보유 논문 파일들)와 인용으로 이어진 서재 밖의 논문 → [(OpenAlex id, 이어진 시드 수)] 많이 이어진 순"""
    net = libnet_load()
    papers = net.get("papers") or {}
    owned_ids = {r["id"] for r in papers.values() if r.get("id")}
    cnt = {}
    for f in seed_files:
        r = papers.get(f)
        if not r or not r.get("id"):
            continue
        for x in set(r.get("refs") or []) | set(r.get("citers") or []):
            if x and x not in owned_ids:
                cnt[x] = cnt.get(x, 0) + 1
    return sorted(((x, c) for x, c in cnt.items() if c >= min_links), key=lambda t: (-t[1], t[0]))[:limit], len(papers)


def fetch_nodes(ids):
    """OpenAlex id 들 → 탐색 결과 노드(50편씩 한 요청)"""
    import mapper
    out = {}
    ids = [i for i in ids if i]
    for k in range(0, len(ids), 50):
        chunk = ids[k:k + 50]
        try:
            d = mapper._get(mapper.API + "/works", {"filter": "openalex:" + "|".join(chunk), "per-page": "50", "select": mapper.SELECT + ",abstract_inverted_index"})
            for it in d.get("results") or []:
                n = _boolean_node(it)
                out[n["id"]] = n
        except Exception:
            pass
    return out


def libnet_gaps(n=30, min_links=3):
    """서재가 가장 많이 인용하는데 서재에 없는 논문 n편 — 인용 이웃 색인에서 세어 OpenAlex 로 제목·저널을 받는다 → 노드 목록(links = 서재와 이어진 가닥 수). /api/libnet?gaps=1 과 연구 노트의 배경이 쓴다"""
    papers = libnet_load().get("papers") or {}
    nb, _n = libnet_neighbors(list(papers.keys()), min_links=min_links, limit=n)
    got = fetch_nodes([x for x, _c in nb])
    rows = []
    for x, c in nb:
        if x in got:
            nd = got[x]; nd.pop("_refs", None); nd.pop("abstract", None)
            nd["links"] = c; nd["abbr"] = journal_abbr(nd.get("venue")); nd["top"] = is_pref_venue(nd.get("venue"))
            rows.append(nd)
    return rows


def lab_counts(groups, limit=20):
    """선별된 논문의 연구 그룹(교신·마지막 저자 + 기관)별 편수 → [{key, pi, pi_id, inst, n, y0, y1, top, recent}] 편수 순. 논문마다 lab 키를 붙인다"""
    cnt = {}
    for g in groups:
        for it in g["items"]:
            key = it.get("pi_id") or (("n:" + it["pi"]) if it.get("pi") else "")
            it["lab"] = key
            if not key:
                continue
            c = cnt.setdefault(key, {"key": key, "pi": it.get("pi") or "", "pi_id": it.get("pi_id") or "", "inst": "", "n": 0, "y0": 9999, "y1": 0, "top": 0, "recent": 0})
            c["n"] += 1
            if it.get("inst") and not c["inst"]:
                c["inst"] = it["inst"]
            y = int(it.get("year") or 0)
            if y:
                c["y0"] = min(c["y0"], y); c["y1"] = max(c["y1"], y)
            c["top"] += 1 if it.get("top") else 0
            c["recent"] += 1 if y >= 2023 else 0
    rows = sorted(cnt.values(), key=lambda r: (-r["n"], -r["recent"], r["pi"]))
    return [dict(r, y0=(r["y0"] if r["y0"] < 9999 else 0)) for r in rows if r["n"] >= 2][:limit]


def lab_recent(author_id, limit=15):
    """그 저자(교신·마지막 저자 id)의 최신 논문 — '이 연구실이 요즘 무엇을 하나'"""
    import mapper
    d = mapper._get(mapper.API + "/works", {"filter": "authorships.author.id:" + author_id, "per-page": str(limit), "sort": "publication_date:desc", "select": mapper.SELECT})
    with _lock:
        tags = load_json(TAGS_PATH, {})
    owned_idx = archive_title_index(tags)
    pref_norm = [_jnorm(x) for x in preferred_journals()]
    out = []
    for it in d.get("results") or []:
        n = _boolean_node(it)
        n.pop("_refs", None)
        n["owned"] = owned_idx.get(mapper.norm_title(n["title"])) or ""
        n["top"] = is_pref_venue(n.get("venue"), pref_norm)
        n["abbr"] = journal_abbr(n.get("venue"))
        out.append(n)
    return out


def openalex_boolean(expr, year="", per_page=100, sources=None, sort=None, author=None, title_only=False):
    """제목+초록 불리언 검색식(AND/OR/NOT/따옴표/괄호 — OpenAlex 가 지원, 와일드카드는 안 됨)으로 검색. (노드 목록, 전체 건수). sources = 저널(source id)로 좁히기"""
    import mapper
    filters = [("title.search:" if title_only else "title_and_abstract.search:") + expr.replace(",", " ")] if expr else []   # 필터 구분자가 쉼표라 검색식 안의 쉼표는 없앤다. title_only = 제목에만(그 대상을 정면으로 다룬 논문)
    if author:
        filters.append("raw_author_name.search:" + re.sub(r"[,|:]", " ", str(author)))
    if str(year).isdigit():
        filters.append("publication_year:>" + str(int(year) - 1))
    if sources:
        filters.append("primary_location.source.id:" + "|".join(sources))
    params = {"filter": ",".join(filters), "per-page": str(per_page), "select": mapper.SELECT + ",abstract_inverted_index,relevance_score"}
    if sort:
        params["sort"] = sort
    d = mapper._get(mapper.API + "/works", params)
    out = [_boolean_node(it) for it in d.get("results", [])]
    return out, d.get("meta", {}).get("count", 0)


def cocitation_counts(ids, max_pages=3, batch=40):
    """결과 논문들을 인용한 논문들(citers)을 묶음으로 받아, 같은 citer 의 참고문헌에 함께 든 쌍을 센다.
    OpenAlex 의 cites: 필터는 1크레딧/요청(검색의 1/10)이라 40편씩 묶어 200건×최대 3쪽 → 검색 한 번에 요청 수 편. 실패해도 맵은 서지결합만으로 그린다."""
    import mapper
    idset = set(ids)
    pair = {}          # (i_id, j_id) → 함께 인용한 논문 수
    citers_of = {k: 0 for k in ids}   # 표본 안에서 각 논문을 인용한 논문 수 (정규화용)
    seen = set()
    for b in range(0, len(ids), batch):
        chunk = ids[b:b + batch]
        for page in range(1, max_pages + 1):
            try:
                d = mapper._get(mapper.API + "/works", {"filter": "cites:" + "|".join(chunk), "per-page": "200", "page": str(page),
                                                        "select": "id,referenced_works"})
            except Exception:
                return pair, citers_of, False
            rows = d.get("results", [])
            for it in rows:
                cid = mapper.wid(it.get("id", ""))
                if cid in seen:
                    continue
                seen.add(cid)
                hit = sorted(k for k in (mapper.wid(x) for x in (it.get("referenced_works") or [])) if k in idset)
                for k in hit:
                    citers_of[k] += 1
                for x in range(len(hit)):
                    for y in range(x + 1, len(hit)):
                        pair[(hit[x], hit[y])] = pair.get((hit[x], hit[y]), 0) + 1
            if len(rows) < 200:
                break
    return pair, citers_of, True


# ---------- 우선 저널 (2026-10-07, 사용자: '마이크로 가공을 검색했는데 MTM·JMPT 보다 AMT 가 너무 많다 — 탑 저널 위주로 찾거나 가중치를') ----------
# OpenAlex 는 관련도 순이라 편수가 많은 저널(AMT)이 결과를 메운다. 우선 저널(설정.json preferred_journals, 없으면 기본 다섯)은
# 사다리의 앞 두 단계에서 그 저널 안에서 따로 한 번 더 검색해 합치고(top), 같은 단계 안에서는 우선 저널을 앞에 둔다. 결과에는 저널별 편수와 약어를 실어 화면이 저널로 거를 수 있게 한다.
_PREF_DEFAULT = ["International Journal of Machine Tools and Manufacture", "Journal of Materials Processing Technology", "CIRP Annals", "Precision Engineering",
                 "Journal of Manufacturing Science and Engineering"]
_ABBR_DEFAULT = {"international journal of machine tools and manufacture": "IJMTM", "journal of materials processing technology": "JMPT",
                 "international journal of advanced manufacturing technology": "AMT", "cirp annals": "CIRP Ann.", "precision engineering": "Prec. Eng.",
                 "journal of manufacturing science and engineering": "JMSE", "journal of manufacturing processes": "JMP", "wear": "Wear",
                 "tribology international": "Trib. Int.", "international journal of mechanical sciences": "IJMS", "cirp journal of manufacturing science and technology": "CIRP JMST",
                 "materials & design": "Mater. Des.", "journal of materials research and technology": "JMR&T", "applied surface science": "Appl. Surf. Sci.",
                 "ceramics international": "Ceram. Int.", "journal of the mechanics and physics of solids": "JMPS", "international journal of plasticity": "IJP",
                 "journal of manufacturing systems": "JMSys", "procedia cirp": "Procedia CIRP", "materials science and engineering a": "MSE A", "journal of cleaner production": "JCP"}
_PREF_ID_PATH = os.path.join(os.path.dirname(ARCHIVE), "관련맵", "저널ID.json")


def _jnorm(name):
    """저널 이름 맞추기용: 소문자, 앞의 the, 구두점 제거, 'CIRP Annals - Manufacturing Technology' 의 꼬리 제거"""
    t = re.sub(r"[^a-z0-9& ]+", " ", str(name or "").lower())
    t = re.sub(r"^the\s+", "", re.sub(r"\s+", " ", t).strip())
    return re.sub(r"\s+manufacturing technology$", "", t) if t.startswith("cirp annals") else t


def preferred_journals():
    import mapper
    v = mapper.settings().get("preferred_journals")
    if isinstance(v, list) and v:
        return [str(x).strip() for x in v if str(x).strip()][:12]
    return list(_PREF_DEFAULT)


def journal_abbr_map():
    """정규화한 저널 이름 → 약어 (수집설정의 저널약어 + 기본)"""
    m = dict(_ABBR_DEFAULT)
    try:
        for k, v in (load_json(os.path.join(BASE, "수집설정.json"), {}).get("저널약어") or {}).items():
            m[_jnorm(k)] = str(v)[:16]
    except Exception:
        pass
    return m


def journal_abbr(venue):
    n = _jnorm(venue)
    if len(n) < 6:        # 저널 이름이 비거나 너무 짧으면(OpenAlex 에 source 가 없는 논문) 맞추지 않는다 — 빈 이름이 첫 키(IJMTM)의 접두어로 맞아 KJMM 논문이 IJMTM 으로 보였다(2026-10-14)
        return ""
    m = journal_abbr_map()
    if n in m:
        return m[n]
    for k, v in m.items():
        if n.startswith(k) or k.startswith(n):
            return v
    return ""


def is_pref_venue(venue, prefs=None):
    n = _jnorm(venue)
    if not n:
        return False
    for p in (prefs if prefs is not None else [_jnorm(x) for x in preferred_journals()]):
        if n == p or n.startswith(p) or p.startswith(n):
            return True
    return False


def pref_file_abbrs():
    """우선 저널의 파일 이름 약어(수집이 붙이는 '연도_약어_저자_제목' 의 약어) — 공부가 논문을 고르고 쓸 때 ★ 로 무게를 둔다.
    수집설정의 저널약어가 있으면 그것, 없으면 수집과 같은 이니셜 규칙(intake.auto_abbrev). 'CIRP Annals - Manufacturing Technology' 처럼 꼬리가 붙은 이름은 꼬리를 뗀 것도 같이."""
    try:
        m = {intake.normalize_journal(k): str(v) for k, v in (load_json(os.path.join(BASE, "수집설정.json"), {}).get("저널약어") or {}).items()}
    except Exception:
        m = {}
    out = set()
    for name in preferred_journals():
        for v in {name, re.sub(r"\s*[-–:]\s*manufacturing technology\s*$", "", name, flags=re.I)}:
            try:
                out.add((m.get(intake.normalize_journal(v)) or intake.auto_abbrev(v)).upper())
            except Exception:
                pass
    return out


def pref_source_ids():
    """우선 저널 → OpenAlex source id (캐시 관련맵\저널ID.json). 못 찾은 저널은 건너뛴다"""
    import mapper
    cache = load_json(_PREF_ID_PATH, {}) or {}
    out, changed = [], False
    for name in preferred_journals():
        key = _jnorm(name)
        hit = cache.get(key)
        if hit is None:
            try:
                d = mapper._get(mapper.API + "/sources", {"search": name, "per-page": "5", "select": "id,display_name,works_count,type"})
                best = None
                for it in d.get("results", []):
                    dn = _jnorm(it.get("display_name"))
                    if dn == key or dn.startswith(key) or key.startswith(dn):
                        best = it
                        break
                if best is None and d.get("results"):
                    best = d["results"][0]
                hit = {"id": mapper.wid(best["id"]) if best else "", "name": (best or {}).get("display_name", "")}
            except Exception:
                hit = {"id": "", "name": "", "err": True}
            if not hit.get("err"):
                cache[key] = hit
                changed = True
        if hit.get("id"):
            out.append(hit["id"])
    if changed:
        try:
            save_json(_PREF_ID_PATH, cache)
        except Exception:
            pass
    return out


def journal_counts(groups):
    """선별된 논문의 저널별 편수 → [{name, abbr, n, top}] 편수 순"""
    prefs = [_jnorm(x) for x in preferred_journals()]
    cnt = {}
    for g in groups:
        for it in g["items"]:
            v = it.get("venue") or ""
            if not v:
                continue
            c = cnt.setdefault(_jnorm(v), {"name": v, "n": 0})
            c["n"] += 1
    rows = [{"name": c["name"], "abbr": journal_abbr(c["name"]), "n": c["n"], "top": is_pref_venue(c["name"], prefs)} for c in cnt.values()]
    rows.sort(key=lambda r: (-r["n"], r["name"]))
    return rows


def results_map(groups, with_cocitation=True):
    """선별된 논문들의 맵: 소주제(색)·피인용(크기)·인용 관계(선).
    유사도 = 서지결합(공통 참고문헌, 둘이 같은 곳을 인용) + 동시인용(남들이 둘을 함께 인용) + 직접 인용."""
    import math
    sel = [(gi, it) for gi, g in enumerate(groups) for it in g["items"]]
    ids = [it["id"] for _, it in sel]
    refs = [set(it.get("_refs") or []) for _, it in sel]
    n = len(sel)
    pair, citers_of, cocit_ok = cocitation_counts(ids) if (with_cocitation and n >= 2) else ({}, {}, False)
    sims = [[0.0] * n for _ in range(n)]
    edges = []
    for i in range(n):
        for j in range(i + 1, n):
            cite = ids[j] in refs[i] or ids[i] in refs[j]
            coup = len(refs[i] & refs[j]) / math.sqrt(len(refs[i]) * len(refs[j])) if refs[i] and refs[j] else 0.0
            cc = pair.get((min(ids[i], ids[j]), max(ids[i], ids[j])), 0)
            ci, cj = citers_of.get(ids[i], 0), citers_of.get(ids[j], 0)
            cocit = cc / math.sqrt(ci * cj) if cc and ci and cj else 0.0
            s = min(1.0, coup * 2 + cocit * 1.5 + (0.6 if cite else 0))
            sims[i][j] = sims[j][i] = round(s, 3)
            # 선 종류: 2 직접 인용 · 3 동시인용 · 1 공통 참고문헌 · 0 (아래) 가장 비슷한 이웃. 넷째 값 = 유사도 (선 굵기·진하기)
            if cite:
                edges.append([i, j, 2, sims[i][j]])
            elif cc >= 2 and cocit >= 0.15:
                edges.append([i, j, 3, sims[i][j]])
            elif coup >= 0.08:
                edges.append([i, j, 1, sims[i][j]])
    # 선이 거의 없는 맵이 되지 않게: 노드마다 가장 비슷한 이웃 3개까지는 약한 선으로 잇는다 (관련맵의 '상위 4개' 와 같은 생각)
    have = {(e[0], e[1]) for e in edges}
    for i in range(n):
        near = sorted(((sims[i][j], j) for j in range(n) if j != i and sims[i][j] > 0.03), reverse=True)[:3]
        for s_, j in near:
            key = (min(i, j), max(i, j))
            if key not in have:
                have.add(key); edges.append([key[0], key[1], 0, s_])
    nodes = [{"g": gi, "id": it["id"], "doi": it.get("doi", ""), "title": it["title"], "year": it["year"], "author": it.get("author", ""),
              "venue": it.get("venue", ""), "cit": it.get("cit", 0), "owned": it.get("owned", ""), "review": bool(it.get("review")), "top": bool(it.get("top")), "lab": it.get("lab", ""),
              "hits": it.get("hits", []), "abstract": (it.get("abstract") or "")[:2500], "kw": (it.get("kw") or [])[:6]} for gi, it in sel]   # 초록·키워드는 맵의 정보 패널용
    return {"nodes": nodes, "edges": edges, "sims": sims, "groups": [g["name"] for g in groups],
            "cocitation": cocit_ok, "citers": len({k for k in citers_of if citers_of[k]})}


def _bool_group(terms):
    """['built-up edge', 'BUE'] → ("built-up edge" OR BUE)"""
    ts = []
    for t in terms or []:
        t = re.sub(r'[",()]', " ", str(t)).strip()
        t = re.sub(r"\s+", " ", t)
        if t and t not in ts:
            ts.append('"%s"' % t if (" " in t or "-" in t) else t)
    return "(" + " OR ".join(ts) + ")" if ts else ""


def build_boolean(concepts, exclude=None):
    parts = [g for g in (_bool_group(c.get("terms")) for c in concepts) if g]
    expr = " AND ".join(parts)
    ex = _bool_group(exclude)
    return (expr + " NOT " + ex) if (expr and ex) else expr


def build_scopus(concepts, exclude=None):
    """OpenAlex 용과 같은 개념·검색어를 Scopus 문법으로: TITLE-ABS-KEY((a OR b) AND (c OR d) AND NOT (e))"""
    parts = [g for g in (_bool_group(c.get("terms")) for c in concepts) if g]
    if not parts:
        return ""
    expr = " AND ".join(parts)
    ex = _bool_group(exclude)
    if ex:
        expr += " AND NOT " + ex
    return "TITLE-ABS-KEY(" + expr + ")"


def _norm_doi(d):
    return (d or "").replace("https://doi.org/", "").replace("http://doi.org/", "").strip().lower()


def scopus_search(query, year="", pages=2, count=25):
    """Scopus 검색 API (무료 키: 한 쪽 25편, view=COMPLETE 로 초록·저자 키워드 포함). (결과 목록, 전체 건수, 오류문)."""
    import requests as rq
    key = _elsevier_key()
    if not key or not query:
        return [], 0, ""
    if str(year).isdigit():
        query += " AND PUBYEAR > {}".format(int(year) - 1)
    out, total = [], 0
    for p in range(pages):
        try:
            r = rq.get("https://api.elsevier.com/content/search/scopus",
                       params={"query": query, "count": count, "start": p * count, "view": "COMPLETE"},
                       headers={"X-ELS-APIKey": key, "Accept": "application/json", "User-Agent": "Athenaeum/0.9"}, timeout=25)
            if r.status_code != 200:
                return out, total, "Scopus {}: {}".format(r.status_code, r.text[:120])
            sr = r.json().get("search-results") or {}
            total = int(sr.get("opensearch:totalResults") or 0)
            entries = sr.get("entry") or []
            if entries and "error" in entries[0]:
                break
            for e in entries:
                title = (e.get("dc:title") or "").strip()
                if not title:
                    continue
                kws = [k.strip() for k in (e.get("authkeywords") or "").split("|") if k.strip()][:6]
                out.append({"eid": e.get("eid") or "", "doi": _norm_doi(e.get("prism:doi")), "title": title,
                            "year": (e.get("prism:coverDate") or "")[:4], "author": ((e.get("dc:creator") or "").split(",")[0] or "").strip(),
                            "venue": e.get("prism:publicationName") or "", "cit": int(e.get("citedby-count") or 0),
                            "abstract": re.sub(r"\s+", " ", (e.get("dc:description") or "")).strip()[:2500], "kw": kws})
            if len(entries) < count:
                break
        except Exception as ex:
            return out, total, "Scopus 오류: " + str(ex)[:120]
    return out, total, ""


def merge_scopus_into(merged, sres, tier):
    """Scopus 결과 중 아직 없는 논문을 합친다. DOI 로 OpenAlex 에 한 번에 조회해(50편씩) 인용 관계·피인용을 붙이고, OpenAlex 에 없으면 Scopus 정보만으로."""
    import mapper
    known = {_norm_doi(n.get("doi")) for n in merged.values() if n.get("doi")}
    fresh = [r for r in sres if r["doi"] and r["doi"] not in known]
    if not fresh:
        return 0
    by_doi = {r["doi"]: r for r in fresh}
    added = 0
    dois = list(by_doi)
    for k in range(0, len(dois), 50):
        chunk = dois[k:k + 50]
        found = set()
        try:
            d = mapper._get(mapper.API + "/works", {"filter": "doi:" + "|".join(chunk), "per-page": "50",
                                                    "select": mapper.SELECT + ",abstract_inverted_index"})
            for it in d.get("results", []):
                n = mapper._node(it, set(), 0, None)
                if n["id"] in merged:
                    continue
                n["_refs"] = [mapper.wid(x) for x in (it.get("referenced_works") or [])]
                inv = it.get("abstract_inverted_index") or {}
                ws = sorted((p, w) for w, ps in inv.items() for p in ps)
                sc = by_doi.get(_norm_doi(n.get("doi")))
                n["abstract"] = (" ".join(w for _, w in ws)[:2500]) or (sc["abstract"] if sc else "")
                if sc and sc.get("kw") and not n.get("kw"):
                    n["kw"] = sc["kw"]
                n["rel"] = 0; n["tier"] = tier; n["src"] = "scopus"
                merged[n["id"]] = n; added += 1
                if sc:
                    found.add(sc["doi"])
        except Exception:
            pass
        for doi in chunk:   # OpenAlex 에 없는 것: Scopus 정보만으로 (인용 관계는 없음)
            if doi in found:
                continue
            r = by_doi[doi]
            nid = "scopus:" + (r["eid"] or doi)
            if nid in merged:
                continue
            merged[nid] = {"id": nid, "doi": "https://doi.org/" + doi, "title": r["title"], "year": r["year"], "author": r["author"],
                           "venue": r["venue"], "cit": r["cit"], "kw": r["kw"], "review": mapper.is_review_title(r["title"]),
                           "abstract": r["abstract"], "rel": 0, "tier": tier, "src": "scopus", "_refs": []}
            added += 1
    return added


def _clean_plan(plan, q):
    """Claude 가 준 검색 계획을 검사·정리. 못 쓰면 입력 그대로 한 개념."""
    cs = []
    for c in (plan or {}).get("concepts") or []:
        if not isinstance(c, dict):
            continue
        terms = [str(t).strip()[:60] for t in (c.get("terms") or []) if str(t).strip()][:10]
        if terms:
            cs.append({"name": str(c.get("name") or terms[0])[:20], "terms": terms, "required": bool(c.get("required", True))})
    cs = cs[:6]
    if not cs:
        cs = [{"name": q[:20], "terms": [q], "required": True}]
    if not any(c["required"] for c in cs):
        cs[0]["required"] = True
    ex = [str(t).strip()[:40] for t in ((plan or {}).get("exclude") or []) if str(t).strip()][:6]
    au = [str(t).strip()[:60] for t in ((plan or {}).get("authors") or []) if isinstance((plan or {}).get("authors"), list) and str(t).strip() and re.search(r"[A-Za-z]", str(t))][:4]
    return {"intent": str((plan or {}).get("intent") or q)[:200], "concepts": cs, "exclude": ex, "authors": au}


def owned_map(items):
    """탐색 결과의 논문들이 지금 서재에 있나 → {id: 파일}. tags 의 제목 정규화 일치 + 막 수집돼 tags 에 아직 없는 파일은 이름의 제목(80자로 잘림) 앞부분 일치(30자 넘게 같으면)"""
    import mapper
    with _lock:
        tags = load_json(TAGS_PATH, {})
    idx = archive_title_index(tags)
    short = [(mapper.norm_title((tags.get(f) or {}).get("title") or parse_name(f)["title"]), f) for f in archive_pdfs()]
    short = [(k, f) for k, f in short if len(k) >= 30]
    out = {}
    for it in (items or [])[:400]:
        k = mapper.norm_title(it.get("title") or "")
        if len(k) < 12:
            continue
        f = idx.get(k) or (next((f for p, f in short if k.startswith(p) or p.startswith(k)), "") if len(k) >= 30 else "")
        if f:
            out[str(it.get("id") or "")] = f
    return out


# ---------- 받을 논문 — 서재에 없는 논문을 찾아 받기 (2026-11-04, 사용자: '공부에서 원하는 논문 없으면 알아서 다운받게끔 페이지 정리해서 올려주거나 알아서 너가 다운받거나') ----------
# 탐색의 결과에 OpenAlex 가 Unpaywall 에서 받은 열린 접근 정보(open_access·best_oa_location)가 실리므로, 열린 접근 PDF 는 서버가 받아 intake.ingest 로 보관소에 넣고
# 그 밖은 출판사(DOI) 링크를 열어 사용자가 기관 접속으로 내려받으면 수집이 다운로드 폴더에서 옮긴다. 유료 논문을 우회해 받는 길은 두지 않는다.
FETCH_DIR = os.path.join(os.path.dirname(ARCHIVE), "수집", "받기")
_OA_CACHE = {}
_FETCH_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Athenaeum/1.1 (academic PDF fetch; +https://github.com/hiyunsang/Athenaeum)",
                  "Accept": "application/pdf,*/*;q=0.8"}


def _doi_plain(d):
    return re.sub(r"^https?://(?:dx\.)?doi\.org/", "", str(d or "").strip(), flags=re.I).strip().lower()


def _oa_key(it):
    i = str((it or {}).get("id") or "")
    return i if re.match(r"^W\d+$", i) else _doi_plain((it or {}).get("doi"))


def oa_lookup(items):
    """[{id, doi}] → {열쇠: {pdf, url, status, ver} | None} — OpenAlex 의 open_access·best_oa_location·locations. 열쇠는 OpenAlex id(W…)나 DOI. 7일 캐시"""
    import mapper
    out, need = {}, {}
    for it in items or []:
        k = _oa_key(it)
        if not k or k in out or k in need:
            continue
        c = _OA_CACHE.get(k)
        if c and time.time() - c[0] < 7 * 86400:
            out[k] = c[1]
        else:
            need[k] = it
    sel = "id,doi,open_access,best_oa_location,locations"
    wids = [k for k in need if k.startswith("W")]
    dois = [k for k in need if not k.startswith("W") and "," not in k]
    got = {}
    for i in range(0, len(wids), 50):
        chunk = wids[i:i + 50]
        try:
            d = mapper._get(mapper.API + "/works", {"filter": "openalex:" + "|".join(chunk), "per-page": str(len(chunk)), "select": sel})
            for r in d.get("results", []):
                got[mapper.wid(r.get("id") or "")] = mapper.oa_of(r)
        except Exception:
            pass
    for i in range(0, len(dois), 40):
        chunk = dois[i:i + 40]
        try:
            d = mapper._get(mapper.API + "/works", {"filter": "doi:" + "|".join(chunk), "per-page": str(len(chunk)), "select": sel})
            for r in d.get("results", []):
                got[_doi_plain(r.get("doi"))] = mapper.oa_of(r)
        except Exception:
            pass
    for k in need:
        out[k] = got.get(k)
        _OA_CACHE[k] = (time.time(), out[k])
    return out


def fetch_pdf(url, dest, depth=0):
    """열린 접근 주소에서 PDF 를 받아 dest 에 쓴다(바이트 수를 돌려줌). HTML(랜딩 페이지)이 오면 citation_pdf_url 메타를 한 번 따라간다. 120 MB 상한"""
    import requests
    from urllib.parse import urljoin
    r = requests.get(url, headers=_FETCH_HEADERS, timeout=(20, 120), stream=True, allow_redirects=True)
    try:
        r.raise_for_status()
        it = r.iter_content(65536)
        first = next(it, b"")
        if first.lstrip()[:5] != b"%PDF-":
            body = first + b"".join(x for _, x in zip(range(24), it))
            m = (re.search(rb'<meta[^>]+name=["\']citation_pdf_url["\'][^>]*content=["\']([^"\']+)', body, re.I) or
                 re.search(rb'<meta[^>]+content=["\']([^"\']+)["\'][^>]*name=["\']citation_pdf_url', body, re.I))
            if m and depth < 1:
                u2 = urljoin(r.url, html_mod.unescape(m.group(1).decode("utf-8", "replace")))
                r.close()
                return fetch_pdf(u2, dest, depth + 1)
            raise RuntimeError("PDF 가 아닌 응답 (%s)" % (r.headers.get("Content-Type") or "?")[:40])
        size = 0
        with open(dest, "wb") as f:
            f.write(first)
            size += len(first)
            for chunk in it:
                f.write(chunk)
                size += len(chunk)
                if size > 120 * 1024 * 1024:
                    raise RuntimeError("120 MB 를 넘는 파일")
        return size
    finally:
        r.close()


# Elsevier 의 공식 기사 API (2026-11-11, 사용자: '다운로드도 — 엘스비어 들어가서 PDF 열어서 내가 늘 다운 눌렀었는데'). ScienceDirect 화면은 스크립트를 막아 열린 접근 논문도 주소로는 못 받았다
# (2026-11-04 의 '하이브리드 OA 둘'). 기사 API 는 키만으로 열린 접근 논문의 전문 PDF 를 주고, 구독 논문은 Elsevier 가 그 요청(기관 IP·키)을 구독자로 인정할 때만 전문을 준다 —
# 인정하지 않으면 첫 쪽만 준다(X-ELS-Status: WARNING - Response limited to first page …). 첫 쪽짜리는 절대 보관소에 넣지 않는다. 권한을 따지는 것은 Elsevier 쪽이고 여기서 돌아가는 길은 없다.
_ELS_STATE_PATH = os.path.join(FETCH_DIR, "_상태.json")
_ELS_NOENT_DAYS = 30     # '구독자로 인정되지 않음' 을 본 뒤 구독 논문에 다시 물어보지 않는 날 수


def _is_elsevier_doi(doi):
    return str(doi or "").lower().startswith("10.1016/")


def _els_noent_t():
    try:
        return float((load_json(_ELS_STATE_PATH, None) or {}).get("els_noent") or 0)
    except (TypeError, ValueError):
        return 0.0


def fetch_caps():
    """화면이 「받기」 를 어디에 보일지 정하는 데 쓰는 것. els: none(키 없음) · no(이 PC 는 구독자로 인정되지 않음 — 열린 접근만) · maybe(아직 물어보지 않음)"""
    if not _elsevier_key():
        return {"els": "none"}
    return {"els": "no" if time.time() - _els_noent_t() < _ELS_NOENT_DAYS * 86400 else "maybe"}


def elsevier_pdf(doi, dest):
    """Elsevier 기사 API 로 PDF 를 받아 dest 에 쓴다(바이트 수). 전문이 아니면(첫 쪽만 · 상태 불명) RuntimeError — 그 파일은 쓰지 않는다"""
    import requests
    key = _elsevier_key()
    if not key:
        raise RuntimeError("Elsevier API 키가 없습니다")
    r = requests.get("https://api.elsevier.com/content/article/doi/" + doi, params={"httpAccept": "application/pdf"},
                     headers={"X-ELS-APIKey": key, "Accept": "application/pdf", "User-Agent": "Athenaeum/1.1"}, timeout=(20, 180), stream=True)
    try:
        if r.status_code != 200:
            raise RuntimeError("Elsevier API 응답 %d" % r.status_code)
        st = (r.headers.get("X-ELS-Status") or "").strip()
        if not st.upper().startswith("OK"):      # 전문일 때만 OK — 그 밖(WARNING … first page … not entitled · 헤더 없음)은 받지 않는다
            if "first page" in st.lower() or "not entitled" in st.lower():
                try:
                    os.makedirs(FETCH_DIR, exist_ok=True)
                    save_json(_ELS_STATE_PATH, {"els_noent": time.time()})
                except Exception:
                    pass
                raise RuntimeError("구독 권한이 확인되지 않아 첫 쪽만 옵니다")
            raise RuntimeError("Elsevier API 가 전문인지 알려 주지 않았습니다 (%s)" % (st[:60] or "상태 없음"))
        it = r.iter_content(65536)
        first = next(it, b"")
        if first.lstrip()[:5] != b"%PDF-":
            raise RuntimeError("PDF 가 아닌 응답 (%s)" % (r.headers.get("Content-Type") or "?")[:40])
        size = 0
        with open(dest, "wb") as f:
            f.write(first)
            size += len(first)
            for chunk in it:
                f.write(chunk)
                size += len(chunk)
                if size > 120 * 1024 * 1024:
                    raise RuntimeError("120 MB 를 넘는 파일")
        return size
    finally:
        r.close()


# ---------- 담아 둔 논문의 링크 모두 열기 (2026-11-11 밤 · 11-12 에 줄임) ----------
# 사용자: '논문탐색에서 폰으로 다운 안되면 다운받을 논문으로 모아놓고, 내가 나중 컴터로 가면 한방에 받게끔' → 처음엔 PDF 가 저절로 받아지는 주소를 출판사마다 짐작해 열었다.
# 그 주소가 실제로 받아지는지는 확인할 수 없었고(출판사가 이 세션의 브라우저를 로봇 확인으로 막는다), 사용자가 다음 날 '그냥 링크만 다 띄워주면 내가 일일이 받는걸로 할게' 라고 해 줄였다:
# 담아 둔 논문의 출판사 화면(https://doi.org/…)을 이 PC 의 기본 브라우저에 새 탭으로 차례로 열 뿐이다. 받는 것은 연구자가 탭마다 하고, 받은 PDF 는 수집이 다운로드 폴더에서 서재로 옮긴다.
# 탭은 띄엄띄엄(WOPEN_EVERY), 한 번에 WOPEN_MAX 편까지만 연다 — 한꺼번에 수십 편을 열면 출판사가 로봇으로 볼 수 있다.
_WOPEN = {"running": False, "t": 0, "total": 0, "done": 0, "items": [], "stop": False}
WOPEN_EVERY = 1.5
WOPEN_MAX = 20


def wopen_view():
    return {"running": _WOPEN["running"], "t": _WOPEN["t"], "total": _WOPEN["total"], "done": _WOPEN["done"], "every": WOPEN_EVERY,
            "items": [{k: it.get(k) for k in ("key", "doi", "title", "url", "opened", "err")} for it in _WOPEN["items"]]}


def _wopen_run():
    import webbrowser
    dry = os.environ.get("ATHENAEUM_NO_OPEN") == "1"      # 시험 — 실제로 브라우저를 띄우지 않는다
    try:
        for i, it in enumerate(_WOPEN["items"]):
            if i:
                t_end = time.time() + WOPEN_EVERY
                while time.time() < t_end and not _WOPEN["stop"]:
                    time.sleep(0.1)
            if _WOPEN["stop"]:
                break
            try:
                if not dry:
                    webbrowser.open_new_tab(it["url"])      # 윈도우에서는 os.startfile — 기본 브라우저의 새 탭
                it["opened"] = time.time()
            except Exception as e:
                it["err"] = str(e)[:120]
            _WOPEN["done"] = i + 1
    finally:
        _WOPEN["running"] = False


def wanted_open(body):
    """담아 둔 논문(또는 준 목록)의 출판사 화면을 이 PC 의 기본 브라우저에 새 탭으로 연다 — WOPEN_EVERY 초 간격, 한 번에 WOPEN_MAX 편까지. 여는 일은 배경에서 하고 바로 돌려준다.
    → {items[{key, doi, title, url}], total, left(이번에 못 연 편수 — 다시 누르면 이어서), nodoi(DOI 가 없어 못 여는 편수), every}"""
    from urllib.parse import quote
    if _WOPEN["running"]:
        return dict(wopen_view(), error="이미 여는 중입니다")
    want = body.get("items")
    if not isinstance(want, list) or not want:
        want = [x for x in notes.wanted_list(sync=True) if not x.get("got") and x.get("mine")]      # 연구자가 담은 것만 — 큰 물음이 적어 둔 것은 「담기」 를 눌러야 든다
    items, seen, nodoi = [], set(), 0
    for x in want:
        if not isinstance(x, dict):
            continue
        doi = _doi_plain(x.get("doi"))
        if not doi:
            nodoi += 1
            continue
        if doi.lower() in seen:
            continue
        seen.add(doi.lower())
        items.append({"key": str(x.get("key") or "")[:80], "doi": doi, "title": str(x.get("title") or "")[:200], "url": "https://doi.org/" + quote(doi, safe="/:()"), "opened": 0})
    left = max(0, len(items) - WOPEN_MAX)
    items = items[:WOPEN_MAX]
    if not items:
        return {"items": [], "total": 0, "left": 0, "nodoi": nodoi, "every": WOPEN_EVERY}
    _WOPEN.update(running=True, t=time.time(), total=len(items), done=0, items=items, stop=False)
    threading.Thread(target=_wopen_run, daemon=True).start()
    return dict(wopen_view(), left=left, nodoi=nodoi)


def wanted_fetch(body):
    """받을 논문 페이지·폰의 「받기」: 열린 접근 PDF 를 받아 보관소에 넣는다. {ok, file, dup} · {oa: False, url, why}(받을 수 있는 판이 없음 — 화면이 출판사 링크를 연다) · {error, url}
    Elsevier 논문(10.1016/)은 키가 있으면 공식 기사 API 부터 — 열린 접근이면 전문이 오고, 구독 논문은 Elsevier 가 이 PC 를 구독자로 인정할 때만 온다(인정하지 않으면 30일 동안 구독 논문에는 다시 묻지 않는다)"""
    doi = _doi_plain(body.get("doi"))
    wid_ = str(body.get("id") or "")
    title = str(body.get("title") or "")[:300]
    oa = body.get("oa") if isinstance(body.get("oa"), dict) else None
    if not oa or not (oa.get("pdf") or oa.get("url")):
        oa = (oa_lookup([{"id": wid_, "doi": doi}]) or {}).get(_oa_key({"id": wid_, "doi": doi}))
    link = ("https://doi.org/" + doi) if doi else ((oa or {}).get("url") or "")
    has_oa = bool(oa and (oa.get("pdf") or oa.get("url")))
    try_els = _is_elsevier_doi(doi) and bool(_elsevier_key()) and (has_oa or fetch_caps()["els"] == "maybe")
    if not has_oa and not try_els:
        return {"oa": False, "url": link, "caps": fetch_caps()}
    os.makedirs(FETCH_DIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9가-힣._ -]+", "_", (title or doi or wid_)[:80]).strip(" ._") or "paper"
    dest = os.path.join(FETCH_DIR, safe + ".pdf")
    tried, err, ok, els_first = [], "", False, False
    cands = (["elsevier-api"] if try_els else []) + ([x for x in ([oa.get("pdf")] + list(oa.get("pdfs") or []) + [oa.get("url")]) if x] if has_oa else [])
    for u in cands:
        if u in tried:
            continue
        tried.append(u)
        try:
            if u == "elsevier-api":
                elsevier_pdf(doi, dest)
            else:
                fetch_pdf(u, dest)
            ok = True
            break
        except Exception as e:
            err = str(e)[:160]
            if u == "elsevier-api" and "첫 쪽" in err:
                els_first = True
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except OSError:
                pass
    if not ok:
        if not has_oa:      # 구독 논문 — Elsevier 가 이 PC 를 구독자로 보지 않았다. 화면은 출판사 링크로
            return {"oa": False, "url": link, "why": err, "caps": fetch_caps()}
        pub_only = all(re.search(r"^https?://([^/]*\.)?(sciencedirect\.com|elsevier\.com|doi\.org)/", u, re.I) for u in tried if u != "elsevier-api")
        if els_first and pub_only:      # 목록에는 열린 접근이라고 적혀 있지만(OpenAlex) Elsevier 자신은 전문을 주지 않고, 다른 곳의 판도 없다 → 구독 논문으로 다룬다
            return {"oa": False, "url": link, "why": "출판사가 열린 접근으로 주지 않는 논문입니다", "caps": fetch_caps()}
        if "PDF 가 아닌 응답" in err:
            err = "그 주소가 PDF 대신 웹 화면을 줍니다(스크립트로는 받을 수 없는 주소)"
        return {"error": "자동으로 받지 못했습니다 — " + (err or "열린 접근 주소가 없음"), "url": link, "oa": True}
    r = intake.ingest(dest, doi=doi, title=title)
    if r.get("file"):
        threading.Thread(target=refresh_new_papers, daemon=True).start()   # 새 논문의 제목·라벨 붙이기
        return {"ok": True, "file": r["file"], "dup": bool(r.get("dup")), "src": "Elsevier API" if tried[-1] == "elsevier-api" else tried[-1]}
    return {"error": r.get("error") or "보관소에 넣지 못했습니다", "url": link, "oa": True}


def plan_search(q, model="opus", hint=""):
    """말로 적은 주제(한국어·영어)를 개념(필수/선택)·동의어 검색 계획으로. model: 탐색은 opus, 연구 노트의 물음마다 도는 세상 문헌 확인은 가벼운 모델(sonnet)"""
    r = ask_claude_json(
        "당신은 공학·과학 문헌 조사 전문가다. 사용자가 말로 적은 조사 주제를 학술 DB(OpenAlex, 영어 제목+초록 불리언 검색)용 검색 계획으로 바꿔라.\n"
        "규칙:\n"
        "- 주제를 2~5개의 '개념'으로 나눈다. 개념마다 영어 검색어 3~8개: 동의어, 약어와 풀네임 둘 다(BUE 와 built-up edge), 표기 변형(in situ / in-situ), 인접 용어. "
        "검색어는 1~4단어의 구. 검색은 제목+초록에서 하므로 논문이 실제로 쓸 법한 말로.\n"
        "- 사용자가 꼭 있어야 한다고 한 것(\"~인데\", \"~한 거\", \"반드시\")은 required=true. \"~든\", \"예를 들면\", \"같은\" 처럼 보기로 든 것들은 하나의 개념으로 묶어 required=false 로 두고 보기들을 그 개념의 검색어로 넣어라 (예: \"LPBF 든 DSS 든\" → 재료 개념, 선택, 검색어에 laser powder bed fusion·LPBF·selective laser melting·duplex stainless steel·DSS).\n"
        "- 너무 일반적인 말(study, analysis, effect)은 검색어로 쓰지 마라.\n"
        "- 제외할 맥락이 분명하면 exclude 에 영어 검색어로.\n"
        "- 사용자가 사람이나 연구실을 적었으면(\"Axinte 그룹\", \"드라구스 악신테\", \"Nottingham 의\") authors 에 그 사람의 영어 성(가능하면 이름까지)을 적어라. 사람을 적지 않았으면 빈 목록. 사람 이름은 개념의 검색어에 넣지 않는다.\n"
        "- JSON 한 줄만: {\"intent\": \"조사 의도 한 문장(한국어)\", \"concepts\": [{\"name\": \"개념 이름(한국어, 짧게)\", \"terms\": [\"...\"], \"required\": true}], \"exclude\": [\"...\"], \"authors\": [\"Axinte\"]}\n\n"
        "[사용자 입력] " + q + (("\n[덧붙임] " + hint) if hint else ""), timeout=180, model=model)
    return _clean_plan(r, q)


# ---------- 세상의 문헌을 대화 안에서 (2026-11-11, 사용자: '연구노트 성능을 더 강화 — 정말 연구가 괜찮은지 논의도 하고 … 선행연구도 잘 알고') ----------
# 연구 노트의 답은 서재 밖의 선행연구를 Claude 의 기억으로 말했다('…로 기억합니다. 먼저 확인해야 합니다' + '탐색:' 줄). 새로움을 묻는 물음에서 가장 중요한 것이 확인되지 않은 채였다.
# (같은 날 밤, 사용자: '세상문헌 말고 내 서재만 봐도 충분한거 아닌가' → 기본은 서재만. 세상의 문헌은 물음이 청하거나 그 주제의 옵션을 '물음마다' 로 둘 때만 찾고, 그 밖에는 world_terms 로 검색 계획만 세워 서재 문장을 찾는 데 쓴다.)
# 이제 물음마다(선행연구·새로움·연구가 되는가를 물을 때) 탐색의 앞 절반 — 검색 계획 → 불리언 사다리 → 우선 저널 안 · 최신 · Scopus → 초록 보강 → 서재 대조 — 을 돌려 20편쯤을 물음에 붙인다.
# Claude 의 선별·분류(탐색의 3단계)는 하지 않는다: 고르는 것은 그 목록을 받은 답이 한다. 검색 계획만 가벼운 모델(sonnet)로 한 번.
_WORLD_CACHE = {}
_WORLD_PLANS = {}      # 글의 해시 → (때, 검색 계획) — 서재만 찾을 때 세운 계획을, 곧이어 세상 문헌을 청하면 그대로 쓴다
_WORLD_PLAN_HINT = ("개념은 중요한 차례로 적는다. 첫 개념은 이 연구가 다루는 대상(현상·재료·공정의 이름)이고 필수다. 방법·조건·척도는 그 뒤에 적는다. 필수 개념은 셋을 넘기지 않는다. "
                    "한 개념에는 같은 것을 가리키는 말만 넣는다 — 재료와 성질(탄탈럼과 이방성), 대상과 방법처럼 서로 다른 것은 개념을 나눈다. 첫 개념의 검색어는 그 재료나 현상의 이름과 그것의 다른 이름뿐이다.")
# 재료와 성질을 한 개념에 OR 로 묶으면('tantalum OR anisotropy') 지진파 이방성 논문까지 걸렸다


def _world_plan(text, model="sonnet"):
    """말로 적은 물음 → 검색 계획(개념마다 영어 검색어). 못 받으면 None. 같은 글은 30분 동안 다시 세우지 않는다"""
    key = hashlib.md5(text.encode("utf-8")).hexdigest()
    c = _WORLD_PLANS.get(key)
    if c and time.time() - c[0] < 1800:
        return json.loads(json.dumps(c[1]))
    plan = plan_search(text, model=model, hint=_WORLD_PLAN_HINT)
    if len(plan["concepts"]) == 1 and plan["concepts"][0]["terms"] and plan["concepts"][0]["terms"][0].startswith(text[:40]):
        return None
    for x in plan["concepts"]:     # 원소 기호 같은 두 글자 검색어('Ta'·'Cu')는 뺀다 — 제목·초록 검색에서는 지질학 논문의 Ta 까지 걸려 '모든 개념을 담은 논문' 맨 앞에 엉뚱한 것이 왔다
        long_t = [t for t in x["terms"] if len(t.strip()) > 2]
        if long_t:
            x["terms"] = long_t
    _WORLD_PLANS[key] = (time.time(), plan)
    if len(_WORLD_PLANS) > 80:
        for k in sorted(_WORLD_PLANS, key=lambda k: _WORLD_PLANS[k][0])[:30]:
            _WORLD_PLANS.pop(k, None)
    return json.loads(json.dumps(plan))


def world_terms(text, model="sonnet"):
    """물음을 영어 검색어로만 푼다 — 세상의 문헌은 찾지 않는다. 연구 노트가 서재 문장을 찾을 때 쓴다(libindex.search 의 extra):
    한국어 물음의 낱말만으로는 같은 것을 다른 말로 적은 서재 논문이 안 걸린다. → {terms[필수 개념부터, 개념마다 여섯], concepts, intent, sec, err}"""
    t0 = time.time()
    plan = _world_plan(text, model)
    if not plan:
        return {"terms": [], "err": "검색 계획을 받지 못했습니다" + ((" — " + claude_error()) if claude_error() else ""), "sec": round(time.time() - t0, 1)}
    seen, terms = set(), []
    for x in sorted(plan["concepts"], key=lambda x: 0 if x["required"] else 1):
        for t in x["terms"][:6]:
            if t and t.lower() not in seen:
                seen.add(t.lower())
                terms.append(t)
    subj = next((x["terms"][:6] for x in plan["concepts"] if x["required"]), [])      # 대상(첫 필수 개념)의 낱말 — 서재에서 그 대상을 다룬 논문을 따로 찾는 데
    return {"terms": terms[:30], "subject": subj, "concepts": [{"name": x["name"], "terms": x["terms"][:6], "required": x["required"]} for x in plan["concepts"]],
            "intent": plan.get("intent", ""), "sec": round(time.time() - t0, 1), "err": ""}


def world_search(text, limit=22, model="sonnet"):
    """말로 적은 물음 → {papers[{id, doi, title, year, venue, abbr, top, author, cit, review, owned, oa, abstract, tier, src}], total, expr, intent, concepts, sec, err}
    tier 0 = 필수 개념을 모두 담은 논문(선택 개념까지 든 것은 full) · 1 = 연구 대상과 조건 하나만 맞은 이웃 · 2 = 그 대상을 다룬 우선 저널의 많이 인용된 논문(고전·리뷰).
    total = 필수 개념을 모두 담은 논문이 데이터베이스 전체에 몇 편인가 · total_all = 선택 개념까지 든 것(선택 개념이 없으면 None).
    사다리는 연구 대상(검색 계획의 첫 필수 개념)을 늘 붙들고 넓힌다 — 처음엔 필수 개념을 하나씩 빼며 넓혔더니 대상이 빠진 조합('마이크로 가공 AND 실시간 관찰')이
    은 필라멘트 합성·CFRP 손상 같은 무관한 논문을 끌고 왔다(2026-11-11, 버 물음에서 20편 가운데 열두 편). 같은 글은 30분 동안 다시 찾지 않는다(취소하고 다시 물을 때)."""
    import mapper
    t0 = time.time()
    key = hashlib.md5(text.encode("utf-8")).hexdigest()
    c = _WORLD_CACHE.get(key)
    if c and time.time() - c[0] < 1800:
        return dict(c[1], cached=True)
    plan = _world_plan(text, model)
    if not plan:
        return {"papers": [], "total": 0, "expr": "", "err": "검색 계획을 받지 못했습니다" + ((" — " + claude_error()) if claude_error() else ""), "sec": round(time.time() - t0, 1)}
    req = [x for x in plan["concepts"] if x["required"]]
    opt = [x for x in plan["concepts"] if not x["required"]]
    subj, rest = req[0], req[1:]
    pref_ids = pref_source_ids()
    pref_norm = [_jnorm(x) for x in preferred_journals()]
    year_recent = str(time.localtime().tm_year - 4)
    merged, last_err = {}, ""

    def take(nodes, tier, via="", **flags):
        for n in nodes:
            m = merged.get(n["id"])
            if m is None:
                n["tier"] = tier
                n["via"] = via
                n.update(flags)
                merged[n["id"]] = n
            else:
                if tier < m.get("tier", 9):
                    m["tier"], m["via"] = tier, via
                for k in ("top", "full"):
                    if flags.get(k):
                        m[k] = True

    def run(concepts, tier, per_page, pref=False, recent=False, scopus=False, via="", **flags):
        """→ (검색식, 데이터베이스 전체에서 걸린 편수 — 모르면 None)"""
        nonlocal last_err
        expr = build_boolean(concepts, plan["exclude"])
        if not expr:
            return "", None
        try:
            res, cnt = openalex_boolean(expr, "", per_page=per_page)
            take(res, tier, via, **flags)
        except Exception as e:
            last_err = str(e)[:200]
            return expr, None
        if pref and pref_ids:      # 우선 저널 안에서 한 번 더 — 편수 많은 저널에 밀린 IJMTM·JMPT 논문
            try:
                take(openalex_boolean(expr, "", per_page=20, sources=pref_ids)[0], tier, via, top=True, **flags)
            except Exception:
                pass
        if recent:                 # 최신 — 관련도 순은 피인용 많은 옛 논문이 앞선다
            try:
                take(openalex_boolean(expr, year_recent, per_page=12, sort="publication_date:desc")[0], tier, via, recent=True, **flags)
            except Exception:
                pass
        if scopus and _elsevier_key():
            try:
                sres, _st, _serr = scopus_search(build_scopus(concepts, plan["exclude"]), "", pages=1)
                if sres:
                    merge_scopus_into(merged, sres, tier)
            except Exception:
                pass
        return expr, (cnt if isinstance(cnt, int) else None)

    # 0: 필수 개념을 모두 담은 논문 — '누가 이미 했나' 의 답. 여기 걸린 편수(total)가 새로움을 가늠하는 첫 숫자다
    strict_expr, total = run(req, 0, 40, pref=True, recent=True, scopus=True, via="req")
    total = total or 0
    total_all = None
    if opt:                        # 그 가운데 선택 개념까지 모두 든 것(full) — 물음과 가장 꼭 맞는 논문이라 맨 앞에 둔다
        total_all = run(req + opt, 0, 25, pref=True, via="all", full=True)[1]
    others = rest + opt
    if len(others) >= 2:           # 1: 대상 + 조건 하나씩 — 대상은 늘 붙든다
        for k, x in enumerate(others[:3]):
            if [subj, x] != req:
                run([subj, x], 1, 20, pref=True, via="pair%d" % k)
    if pref_ids:                   # 2: 그 대상을 다룬 우선 저널의 많이 인용된 논문 — 분야의 고전과 리뷰
        try:
            ex1 = build_boolean([subj], plan["exclude"])
            if ex1:
                take(openalex_boolean(ex1, "", per_page=12, sources=pref_ids, sort="cited_by_count:desc", title_only=True)[0], 2, "classic", top=True, classic=True)   # 제목에 그 대상이 든 것만 — 초록에 스친 논문(모델링 리뷰 같은)은 뺀다
        except Exception:
            pass
    if not merged:
        return {"papers": [], "total": 0, "expr": strict_expr, "intent": plan.get("intent", ""), "err": last_err or "", "sec": round(time.time() - t0, 1)}
    items = list(merged.values())
    this_year = time.localtime().tm_year
    # 제목에 연구 대상이 든 논문을 앞세운다 — 초록 어딘가에 낱말이 스친 논문(버 물음에 걸린 레이저 절단·나노유체 논문)이 최근 논문 자리를 채우던 것을 막는다.
    # 대상의 머리 낱말 = 대상 개념의 검색어들에 가장 자주 든 낱말('burr formation'·'micro burr'·'burr types' → burr)
    wnorm = lambda x: re.sub(r"[^a-z0-9]+", " ", (x or "").lower()).strip()
    sterms = [wnorm(t) for t in subj["terms"] if wnorm(t)]
    wc = {}
    for t in sterms:
        for w in set(x for x in t.split() if len(x) >= 3):
            wc[w] = wc.get(w, 0) + 1
    top_c = max(wc.values()) if wc else 0
    heads = [w for w, c in wc.items() if c == top_c] if top_c >= max(2, (len(sterms) + 1) // 2) else []

    def subj_in_title(n):
        t = wnorm(n.get("title"))
        if any((" " + x + " ") in (" " + t + " ") for x in sterms):
            return True
        tw = t.split()
        return bool(heads) and all(any(w.startswith(h) for w in tw) for h in heads)

    for n in items:
        n.pop("_refs", None)
        if not n.get("top") and is_pref_venue(n.get("venue"), pref_norm):
            n["top"] = True
        try:
            n["year"] = int(n.get("year") or 0)
        except (TypeError, ValueError):
            n["year"] = 0
        n["_st"] = subj_in_title(n)
    any_st = any(n["_st"] for n in items)
    # 차례: 제목에 대상이 있고 모든 개념을 담은 것 → 제목에 대상이 있는 것 → 초록에서만 모든 개념이 걸린 것 → 그 밖. 그 안에서는 우선 저널 · 관련도 · 피인용
    okey = lambda n: ((0 if n.get("full") else 1) if n["_st"] else (2 if n.get("full") else 3), 0 if n.get("top") else 1, -(n.get("rel") or 0), -(n.get("cit") or 0))
    t0s, t1s, t2s = (sorted([n for n in items if n.get("tier", 9) == k], key=okey) for k in (0, 1, 2))
    t2s = sorted(t2s, key=lambda n: -(n.get("cit") or 0))
    seen_t = set()                 # 같은 논문의 학회판·저널판(DOI 가 달라 따로 걸린다)은 앞선 것 하나만
    def uniq(L):
        out = []
        for n in L:
            k = re.sub(r"[^a-z0-9]+", "", (n.get("title") or "").lower())[:70]
            if k and k in seen_t:
                continue
            seen_t.add(k)
            out.append(n)
        return out
    t0s, t1s, t2s = uniq(t0s), uniq(t1s), uniq(t2s)
    by_via, rr = {}, []            # 1단계는 검색마다 고르게(관련도 점수는 검색식끼리 견줄 수 없다) — 돌아가며 하나씩
    for n in t1s:
        by_via.setdefault(n.get("via") or "", []).append(n)
    while len(rr) < 8 and any(by_via.values()):
        for v in list(by_via):
            if by_via[v] and len(rr) < 8:
                rr.append(by_via[v].pop(0))
    picked = t0s[:9] + rr + t2s[:3]
    have = {n["id"] for n in picked}
    fresh = sorted([n for n in items if n["id"] not in have and n.get("tier", 9) <= 1 and n["year"] >= this_year - 3 and (n["_st"] or not any_st)],
                   key=lambda n: (n.get("tier", 9), 0 if n.get("top") else 1, -n["year"], -(n.get("cit") or 0)))[:3]   # 최근 3년의 것 세 자리 — 제목에 대상이 든 것만
    picked += fresh
    have |= {n["id"] for n in fresh}
    for pool in (t0s, t1s, t2s):
        for n in pool:
            if len(picked) >= limit:
                break
            if n["id"] not in have:
                picked.append(n)
                have.add(n["id"])
    picked = sorted(picked[:limit], key=lambda n: (n.get("tier", 9),) + okey(n))
    try:
        fill_abstracts_scopus(picked)
    except Exception:
        pass
    try:
        om = owned_map([{"id": n["id"], "title": n["title"]} for n in picked])
    except Exception:
        om = {}
    out = []
    for n in picked:
        out.append({"id": n["id"], "doi": n.get("doi") or "", "title": (n.get("title") or "")[:240], "year": n["year"], "venue": n.get("venue") or "", "abbr": journal_abbr(n.get("venue")),
                    "top": bool(n.get("top")), "author": n.get("author") or "", "cit": n.get("cit") or 0, "review": bool(n.get("review")), "owned": om.get(n["id"], ""), "oa": n.get("oa"),
                    "abstract": (n.get("abstract") or "")[:1200], "tier": n.get("tier", 0), "full": bool(n.get("full")), "src": n.get("src") or "openalex"})
    res = {"papers": out, "total": total, "total_all": total_all, "found": len(items), "strict": sum(1 for n in items if n.get("tier", 9) == 0), "expr": strict_expr, "intent": plan.get("intent", ""),
           "concepts": [{"name": x["name"], "terms": x["terms"][:6], "required": x["required"]} for x in plan["concepts"]], "sec": round(time.time() - t0, 1), "err": ""}
    _WORLD_CACHE[key] = (time.time(), res)
    if len(_WORLD_CACHE) > 60:
        for k in sorted(_WORLD_CACHE, key=lambda k: _WORLD_CACHE[k][0])[:20]:
            _WORLD_CACHE.pop(k, None)
    return res


def _run_smart(q, year, key, plan=None):
    """스마트 탐색: (Claude 검색 계획 →) 불리언 검색 사다리 → Claude 선별·소주제 분류.
    사다리: 전체(필수+선택) → 필수만 → 필수 개념 하나씩 뺀 것(3개 이상일 때). 앞 단계에서 찾힌 논문이 우선."""
    import mapper

    def stage(s):
        job = _jobs.get(key)
        if job and job.get("status") == "running":
            job["stage"] = s

    plan_failed = False
    if plan:
        plan = _clean_plan(plan, q)
    else:
        stage("1/3 검색 계획 만드는 중")
        plan = plan_search(q)
        plan_failed = len(plan["concepts"]) == 1 and plan["concepts"][0]["terms"] == [q]   # AI 가 계획을 주지 않아 적은 말 그대로 한 개념이 됨(로그인 만료·한도) — 화면이 까닭을 알린다
    req = [c for c in plan["concepts"] if c["required"]]
    opt = [c for c in plan["concepts"] if not c["required"]]
    ladder = []
    if opt:
        ladder.append(("전체 (필수+선택)", req + opt, 100))
    ladder.append(("필수만" if opt else "전체", req, 100))
    if len(req) >= 3:
        for i, c in enumerate(req):
            ladder.append(("'%s' 빼고" % c["name"], req[:i] + req[i + 1:], 40))

    stage("2/3 검색 중 (0/{})".format(len(ladder)))
    merged, queries, last_err = {}, [], ""
    pref_ids = pref_source_ids()
    pref_norm = [_jnorm(x) for x in preferred_journals()]
    for i, (label, concepts, per_page) in enumerate(ladder):
        expr = build_boolean(concepts, plan["exclude"])
        total, got = 0, 0
        if expr:
            try:
                res, total = openalex_boolean(expr, year, per_page=per_page)
                for n in res:
                    if n["id"] not in merged:
                        n["tier"] = i
                        merged[n["id"]] = n
                        got += 1
            except Exception as e:
                total = "실패"; last_err = str(e)[:400]
        qrec = {"q": label, "expr": expr, "total": total, "new": got}
        if expr and pref_ids and i < 2:   # 우선 저널 안에서 한 번 더 — 편수가 많은 저널에 밀려 빠진 IJMTM·JMPT 논문을 건진다
            try:
                pres, ptotal = openalex_boolean(expr, year, per_page=per_page, sources=pref_ids)
                pnew = 0
                for n in pres:
                    n["top"] = True
                    if n["id"] not in merged:
                        n["tier"] = i
                        merged[n["id"]] = n
                        pnew += 1
                    else:
                        merged[n["id"]]["top"] = True
                qrec["top"] = {"total": ptotal, "got": len(pres), "new": pnew}
            except Exception as e:
                qrec["top"] = {"total": "실패", "got": 0, "new": 0}
            if i == (1 if opt else 0):   # 필수만 단계에서는 우선 저널의 최신 논문도 — 관련도 순은 피인용 많은 옛 논문이 앞서 150편 중 2024년 이후가 8편뿐이었다(2026-10-07)
                try:
                    rres, _rt = openalex_boolean(expr, year, per_page=60, sources=pref_ids, sort="publication_date:desc")
                    rnew = 0
                    for n in rres:
                        n["top"] = True
                        if n["id"] not in merged:
                            n["tier"] = i; n["recent"] = True
                            merged[n["id"]] = n; rnew += 1
                    qrec["recent"] = {"got": len(rres), "new": rnew}
                except Exception:
                    qrec["recent"] = {"got": 0, "new": 0}
        if expr and _elsevier_key():   # Scopus 도 나란히 (키가 있을 때): OpenAlex 가 놓친 논문 보완, 초록·키워드 동봉
            sres, stotal, serr = scopus_search(build_scopus(concepts, plan["exclude"]), year, pages=2 if per_page >= 100 else 1)
            qrec["scopus"] = {"total": stotal if not serr else "실패", "got": len(sres), "new": merge_scopus_into(merged, sres, i) if sres else 0}
        queries.append(qrec)
        stage("2/3 검색 중 ({}/{})".format(i + 1, len(ladder)))
    stage("2/3 내 서재 훑는 중")
    seed_files = []
    try:
        nfiles, nadd, nseen, seed_files = library_scan(plan, merged)
        queries.append({"q": "내 서재", "expr": "서재 논문의 본문을 검색 계획의 개념으로 훑어, 주제를 말하는 보유 논문을 결과에 더한다", "total": nfiles, "new": nadd, "lib": {"seen": nseen}})
    except Exception as e:
        queries.append({"q": "내 서재", "expr": str(e)[:200], "total": "실패", "new": 0})
    if seed_files:   # 서재의 인용 이웃: 주제가 맞는 보유 논문 둘 이상과 인용으로 이어진 서재 밖의 논문(낱말과 무관하게 분야의 핵심·리뷰가 잡힌다)
        stage("2/3 서재의 인용 이웃 찾는 중")
        try:
            nb, nidx = libnet_neighbors(seed_files)
            fresh = [x for x, _c in nb if x not in merged]
            got = fetch_nodes(fresh) if fresh else {}
            nadd = 0
            for x, c in nb:
                if x in merged:
                    merged[x]["links"] = c
                elif x in got:
                    n = got[x]
                    n.update(tier=1, rel=1000 + 10 * c, links=c, via="libnet")
                    merged[x] = n; nadd += 1
            queries.append({"q": "서재의 인용 이웃", "expr": "주제가 맞는 보유 논문 %d편과 두 편 이상 인용으로 이어진 논문 (색인한 서재 논문 %d편)" % (len(seed_files), nidx),
                            "total": len(nb), "new": nadd, "libnet": {"indexed": nidx, "seeds": len(seed_files), "building": _libnet["building"]}})
        except Exception as e:
            queries.append({"q": "서재의 인용 이웃", "expr": str(e)[:200], "total": "실패", "new": 0})
    for name in plan.get("authors") or []:   # 검색어에 적은 사람: 그 저자의 주제 논문 + 최신 논문
        stage("2/3 저자 %s 의 논문" % name)
        try:
            expr_req = build_boolean(req, plan["exclude"])
            ares, atotal = openalex_boolean(expr_req, year, per_page=40, author=name)
            ares2, _t2 = openalex_boolean("", year, per_page=20, author=name, sort="publication_date:desc")
            anew = 0
            for n in ares + ares2:
                if n["id"] not in merged:
                    n.update(tier=0, rel=5000, hint=name)
                    merged[n["id"]] = n; anew += 1
                else:
                    merged[n["id"]]["hint"] = name
            queries.append({"q": "저자 " + name, "expr": "%s AND 저자 %s (주제 논문 %d편 + 최신 20편)" % (expr_req, name, atotal if isinstance(atotal, int) else 0), "total": atotal, "new": anew})
        except Exception as e:
            queries.append({"q": "저자 " + name, "expr": str(e)[:200], "total": "실패", "new": 0})
    if not merged and last_err:
        raise RuntimeError(last_err)   # OpenAlex 한도 소진 등 — 빈 결과 대신 이유를 보여 준다
    with _lock:
        tags = load_json(TAGS_PATH, {})
    owned_idx = archive_title_index(tags)
    items = list(merged.values())
    for n in items:
        n["owned"] = owned_idx.get(mapper.norm_title(n["title"])) or ""
        if not n.get("top") and is_pref_venue(n.get("venue"), pref_norm):
            n["top"] = True
    items.sort(key=lambda n: (n["tier"], 0 if n.get("top") else 1, -n["rel"], -n["cit"]))   # 엄격한 검색에서 나온 것 → 우선 저널 → 관련도 → 피인용
    keep = sorted([n for n in items if n.get("via") == "libnet"], key=lambda n: -n.get("links", 0))[:20]   # 서재의 인용 이웃은 관련도 점수가 없어 뒤로 밀린다 — 20편 자리를 따로(처음엔 33편이 모두 150 밖으로 잘렸다, 2026-10-07)
    others = [n for n in items if n.get("via") != "libnet"]
    budget = 150 - len(keep)
    tops_all = [n for n in others if n.get("top")]
    recent = [n for n in tops_all if n.get("recent")][:20]     # 최신순 질의로 들어온 것도 관련도 점수가 없다 — 20편 자리를 남긴다
    tops = [n for n in tops_all if not n.get("recent")][:min(100, budget) - len(recent)] + recent   # 우선 저널이 전부를 메우지는 않게 — 150 가운데 많아야 100
    rest = [n for n in others if not n.get("top")][:budget - len(tops)]
    items = sorted(tops + rest + keep, key=lambda n: (n["tier"], 0 if n.get("top") else 1, -n["rel"], -n["cit"]))
    fill_abstracts_scopus(items, stage)   # OpenAlex 에 초록이 없는 후보(Elsevier 등)는 Scopus 로 보강 — Claude 선별 정확도와 정보 패널용

    stage("3/3 Claude가 선별·분류 중 ({}편)".format(len(items)))
    listing = "\n".join("[{}] ({}{}{}) {} :: {}".format(i, n["year"], ", 리뷰" if n.get("review") else "", ", 보유" if n.get("owned") else "", n["title"][:120], (n["abstract"] or "")[:220])
                        for i, n in enumerate(items))
    concept_txt = "\n".join("- {} ({}): {}".format(c["name"], "필수" if c["required"] else "선택", ", ".join(c["terms"])) for c in plan["concepts"])
    verdict = ask_claude_json(
        "당신은 문헌 조사 전문가다. 사용자의 조사 의도와 개념 조건에 맞는 논문만 골라 소주제(연구 동네)별로 묶어라.\n"
        "[조사 의도] " + plan["intent"] + "\n"
        "[개념 조건]\n" + concept_txt + "\n"
        "[제외] " + (", ".join(plan["exclude"]) or "없음") + "\n"
        "규칙:\n- '필수' 개념을 하나라도 실제로 다루지 않는 논문(제목·초록으로 판단), 의도와 무관한 논문, 제외 맥락의 논문은 excluded 에 번호로.\n"
        "- 판단 원칙: 필수 개념을 제목·초록에서 실제로 다루면 포함한다. 확실히 무관하거나 제외 맥락일 때만 excluded. 애매하면 포함하고 소주제 이름에 그 차이를 드러내라 (사용자가 목록에서 거를 수 있다).\n"
        "- '보유' 는 사용자 서재의 논문으로, 본문을 훑어 이 주제를 말한다고 확인된 것이다 — 초록이 없거나 짧아도 excluded 에 넣지 않는다.\n"
        "- 관련 논문은 3~7개 소주제로 묶고, 소주제마다 한국어 이름과 한 줄 설명. 각 소주제 안에서는 중요도 순.\n"
        "- hits: 논문 번호마다 그 논문이 해당하는 '선택' 개념의 검색어(영어, 짧게, 예: LPBF, DSS)를 적어라. 선택 개념이 없으면 빈 객체.\n"
        "- JSON 한 줄만: {\"groups\": [{\"name\": \"...\", \"why\": \"...\", \"items\": [번호...]}], \"excluded\": [번호...], \"hits\": {\"번호\": [\"...\"]}}\n\n"
        "[논문 목록: 번호 (연도) 제목 :: 초록]\n" + listing, timeout=300)
    groups = []
    if verdict and verdict.get("groups"):
        hits = verdict.get("hits") if isinstance(verdict.get("hits"), dict) else {}
        for k, v in hits.items():
            try:
                i = int(k)
                if 0 <= i < len(items) and isinstance(v, list):
                    items[i]["hits"] = [str(x)[:30] for x in v][:4]
            except (ValueError, TypeError):
                pass
        used = set()
        for g in verdict["groups"]:
            idxs = [i for i in g.get("items", []) if isinstance(i, int) and 0 <= i < len(items) and i not in used]
            used.update(idxs)
            if idxs:
                groups.append({"name": g.get("name", ""), "why": g.get("why", ""),
                               "items": [items[i] for i in idxs]})
        exc_idx = [i for i in verdict.get("excluded", []) if isinstance(i, int) and 0 <= i < len(items) and i not in used]
        excluded = len(exc_idx)
        excluded_items = [{k: items[i].get(k) for k in ("id", "doi", "title", "year", "author", "venue", "cit", "owned", "review", "via", "links", "hint")} for i in exc_idx]
        leftover = [items[i] for i in range(len(items))
                    if i not in used and i not in set(verdict.get("excluded", []))]
        if leftover:
            groups.append({"name": "기타 관련", "why": "소주제로 묶이지 않은 관련 논문", "items": leftover})
    else:
        groups = [{"name": "검색 결과 (분류 실패)", "why": "Claude 분류에 실패해 검색 순서대로 표시", "items": items}]
        excluded = 0; excluded_items = []
    stage("마무리: 인용 관계 조사 중")
    labs = lab_counts(groups)    # 맵 노드에 lab 키가 붙으려면 맵을 만들기 전에 — 뒤에 두었더니 맵에서 그룹을 누르면 아무것도 안 남았다(2026-10-07)
    rmap = results_map(groups)
    for n in items:
        n.pop("_refs", None)
    for n in items:
        n["abbr"] = journal_abbr(n.get("venue"))
    _jobs[key] = {"status": "done", "result": {
        "intent": plan["intent"], "exclude": ", ".join(plan["exclude"]), "plan": plan,
        "queries": queries, "groups": groups, "excluded": excluded, "excluded_items": excluded_items, "candidates": len(items), "map": rmap,
        "journals": journal_counts(groups), "pref_journals": preferred_journals(), "top_count": sum(1 for g in groups for it in g["items"] if it.get("top")),
        "labs": labs, "libnet": {"indexed": len((libnet_load().get("papers") or {})), "building": _libnet["building"]},
        "plan_failed": plan_failed, "ai_problem": (claude_error() or engine_missing_msg() or "") if (plan_failed or not (verdict and verdict.get("groups"))) else ""}}


NOTES_DIR = os.path.join(os.path.dirname(ARCHIVE), "메모")
# 읽기 기록: 읽기 화면이 30초마다 보내는 신호를 논문별(마지막 시각·누적 초·스크롤 위치)과 날짜별(초·논문별 초)로 쌓는다.
# 홈의 '최근 읽음'·'읽음 9/3 · 12분 · 62%' 표시와 자기관리 앱(MAENG_worklog) 연동용. 하루 경계는 새벽 4시(worklog와 동일)
READLOG_PATH = os.path.join(os.path.dirname(ARCHIVE), "읽기기록.json")


def load_readlog():
    return load_json(READLOG_PATH, {"papers": {}, "days": {}})


def record_reading(name, kind, pos, sec):
    sec = max(0, min(int(sec or 0), 120))
    now = time.time()
    with _lock:
        rl = load_readlog()
        p = rl["papers"].setdefault(name, {"first": now, "sec": 0, "pos": {}, "n": 0})
        if now - (p.get("last") or 0) > 1800:  # 30분 넘게 비었다가 다시 열면 새 회차
            p["n"] = p.get("n", 0) + 1
        p["last"] = now
        p["sec"] = int(p.get("sec", 0)) + sec
        p["kind"] = kind
        if pos is not None:
            try:
                p.setdefault("pos", {})[kind] = round(float(pos), 3)
            except (TypeError, ValueError):
                pass
        if sec:
            day = time.strftime("%Y-%m-%d", time.localtime(now - 4 * 3600))
            d = rl["days"].setdefault(day, {"sec": 0, "papers": {}})
            d["sec"] = int(d.get("sec", 0)) + sec
            d["papers"][name] = int(d["papers"].get(name, 0)) + sec
        save_json(READLOG_PATH, rl)


# 읽을 논문(즐겨찾기): 나중에 읽으려고 담아 둔 논문. 주제별 목록 이름을 하나 붙일 수 있다 — 홈·읽기 창·휴대폰 화면의 ★ 가 같은 파일을 본다
# (2026-11-08, 사용자: '논문 즐겨찾기 기능 — 나중에 읽게끔, 내가 딱 읽고 싶은 주제 논문들 이런 건 해 놓고 싶음'). 읽기기록.json 옆, 백업에 든다.
STARS_PATH = os.path.join(os.path.dirname(ARCHIVE), "읽을논문.json")


def load_stars():
    d = load_json(STARS_PATH, {"papers": {}, "lists": []})
    if not isinstance(d.get("papers"), dict):
        d["papers"] = {}
    if not isinstance(d.get("lists"), list):
        d["lists"] = []
    return d


def stars_view(d=None):
    """{papers: {파일: {t, list}}, lists: [목록 이름 …], counts: {목록: 편수, "": 목록 없는 편수}, n}"""
    d = d or load_stars()
    counts = {}
    for e in d["papers"].values():
        k = (e.get("list") or "") if isinstance(e, dict) else ""
        counts[k] = counts.get(k, 0) + 1
    return {"papers": d["papers"], "lists": d["lists"], "counts": counts, "n": len(d["papers"])}


def stars_op(body):
    """{op: set, file, list} 담기(이미 담긴 것은 목록만 바꿈) · {op: del, file} 빼기 · {op: list_add, name} · {op: list_rename, name, to}
    · {op: list_del, name, keep} 목록 없애기(keep 이면 그 논문들은 목록 없이 남고, 아니면 같이 뺀다) · {op: list_order, order}"""
    op = body.get("op")
    name = os.path.basename(body.get("file") or "")
    lname = (body.get("list") if op == "set" else body.get("name")) or ""
    lname = re.sub(r"\s+", " ", str(lname)).strip()[:60]
    with _lock:
        d = load_stars()
        ps, ls = d["papers"], d["lists"]
        if op == "set":
            if not name or not os.path.isfile(os.path.join(ARCHIVE, name)):
                return {"error": "서재에서 그 논문을 찾지 못했습니다"}
            e = ps.get(name) if isinstance(ps.get(name), dict) else {"t": time.time()}
            e["list"] = lname
            ps[name] = e
            if lname and lname not in ls:
                ls.append(lname)
        elif op == "del":
            ps.pop(name, None)
        elif op == "list_add":
            if lname and lname not in ls:
                ls.append(lname)
        elif op == "list_rename":
            to = re.sub(r"\s+", " ", str(body.get("to") or "")).strip()[:60]
            if lname in ls and to and to != lname:
                if to in ls:
                    ls.remove(lname)
                else:
                    ls[ls.index(lname)] = to
                for e in ps.values():
                    if isinstance(e, dict) and e.get("list") == lname:
                        e["list"] = to
        elif op == "list_del":
            if lname in ls:
                ls.remove(lname)
            for f in list(ps):
                if isinstance(ps[f], dict) and ps[f].get("list") == lname:
                    if body.get("keep"):
                        ps[f]["list"] = ""
                    else:
                        ps.pop(f)
        elif op == "list_order":
            order = [x for x in (body.get("order") or []) if x in ls]
            d["lists"] = order + [x for x in ls if x not in order]
        else:
            return {"error": "모르는 op"}
        save_json(STARS_PATH, d)
    return stars_view(d)


def notes_path(name):
    return os.path.join(NOTES_DIR, os.path.splitext(name)[0] + ".json")


def load_notes(name):
    data = load_json(notes_path(name), {"notes": [], "qa": []})
    # 질문 항목마다 고유 id (답글 스레드·삭제용). 예전 항목에는 시각+순번으로 부여
    for i, x in enumerate(data.get("qa", [])):
        if not x.get("id"):
            x["id"] = "q" + re.sub(r"[^0-9]", "", x.get("t", "")) + "_" + str(i)
    return data


def save_notes(name, data):
    os.makedirs(NOTES_DIR, exist_ok=True)
    save_json(notes_path(name), data)


def pdf_pages_text(name, per_page=3500):
    """페이지별 원문 텍스트 (위치 찾기·질문 답변용)."""
    from pypdf import PdfReader
    reader = PdfReader(os.path.join(ARCHIVE, name))
    if reader.is_encrypted:
        reader.decrypt("")
    pages = []
    for i, p in enumerate(reader.pages):
        t = " ".join((p.extract_text() or "").split())
        pages.append(t[:per_page])
    return pages


def _read_app_version():
    try:
        return io.open(os.path.join(BASE, "VERSION"), encoding="utf-8").read().strip()
    except Exception:
        return "?"


def ui_stamp():
    """화면 파일(html·js·css)이 마지막으로 바뀐 때. 프로그램을 고쳐도 이미 열린 창은 옛 화면 그대로라, 창이 이 값을 견줘 '새로 고침'을 알린다."""
    try:
        return int(max(os.path.getmtime(os.path.join(BASE, f)) for f in os.listdir(BASE) if f.endswith((".html", ".js", ".css"))))
    except (OSError, ValueError):
        return 0


APP_VERSION = _read_app_version()   # 켤 때 한 번만 읽는다 — 업데이트로 파일이 바뀌어도 옛 프로세스는 옛 판을 알려야 launch_check 가 바꿔 켤 수 있다


def app_version():
    return APP_VERSION


def claude_text(prompt, timeout=240, model="opus", effort=None):
    """글 하나를 묻고 글로 받는다(실패하면 None). 엔진이 Codex 면 codex_run 으로 — 모듈들은 이 함수를 주입받아 쓴다."""
    if engine() == "codex":
        r = codex_run(prompt, timeout=timeout, model=model, effort=effort, tools="")
        return (r.get("text") or None) if r else None
    exe = find_claude()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-p", "--model", model, "--output-format", "text"] + (["--effort", effort] if effort else []),
                           input=prompt.encode("utf-8"), capture_output=True, timeout=timeout, **_claude_kw())
        out = r.stdout.decode("utf-8", "replace").strip()
        _note_claude(r.returncode, out, r.stderr.decode("utf-8", "replace"))
        return (out or None) if r.returncode == 0 and "failed to authenticate" not in out.lower() else None
    except Exception:
        return None


_CLAUDE_PROCS = {}        # job 이름 → 돌고 있는 claude 프로세스 (대화의 「취소」 가 끊는다)
_CLAUDE_CANCELLED = {}    # job 이름 → 취소한 시각 (끊긴 호출이 '취소됨'을 알고 오류로 적지 않게; 프로세스가 뜨기 전에 취소해도 걸리게)
_PROC_LOCK = threading.Lock()


def _kill_tree(p):
    """claude 프로세스와 그 자식(도구 프로세스)을 끊는다."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True, timeout=15, **_no_window())
        else:
            p.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def _claude_proc(args, data, timeout, kw, job=None):
    """subprocess.run 과 같지만, job 이름을 주면 도는 동안 claude_cancel(job) 으로 끊을 수 있다 → (returncode, stdout, stderr: 글)."""
    if job:
        with _PROC_LOCK:
            if job in _CLAUDE_CANCELLED:        # 프로세스가 뜨기 전에 취소됐다 (물음을 만드는 1~2초 사이)
                return -1, "", "cancelled"
    p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    if job:
        with _PROC_LOCK:
            _CLAUDE_PROCS[job] = p
    try:
        out, err = p.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        p.communicate()
        raise
    finally:
        if job:
            with _PROC_LOCK:
                if _CLAUDE_PROCS.get(job) is p:
                    _CLAUDE_PROCS.pop(job, None)
    return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def claude_cancel(job):
    """돌고 있는 claude 호출을 이름으로 끊는다 (대화의 「취소」, 2026-10-09). 끊었으면 True, 아직 안 떴거나 이미 끝났으면 False
    (안 뜬 것은 _claude_proc 이 뜨기 전에 보고 바로 취소로 끝낸다)."""
    if not job:
        return False
    with _PROC_LOCK:
        _CLAUDE_CANCELLED[job] = time.time()
        for k in [k for k, t in _CLAUDE_CANCELLED.items() if time.time() - t > 3600]:   # 오래된 흔적은 치운다
            _CLAUDE_CANCELLED.pop(k, None)
        p = _CLAUDE_PROCS.get(job)
    if not p:
        return False
    _kill_tree(p)
    return True


def claude_cancelled(job):
    """방금 끝난 호출이 취소로 끝났나 (한 번 물으면 지운다)."""
    with _PROC_LOCK:
        return _CLAUDE_CANCELLED.pop(job, None) is not None


def _attach_blocks(attach):
    """[(이름, 그림 경로)] → 첫 메시지에 넣을 조각들(이름 글 · 그림). 못 읽거나 4MB 를 넘는 것은 뺀다"""
    import base64
    out = []
    for name, p in attach or ():
        try:
            if os.path.getsize(p) > 4000000:
                continue
            with open(p, "rb") as fh:
                b = base64.b64encode(fh.read()).decode("ascii")
        except OSError:
            continue
        out += [{"type": "text", "text": "[%s]" % name}, {"type": "image", "source": {"type": "base64", "media_type": "image/png" if p.lower().endswith(".png") else "image/jpeg", "data": b}}]
    return out


def claude_run(prompt, timeout=600, model="opus", effort=None, tools=None, cwd=None, add_dirs=(), system=None, job=None, images=(), attach=()):
    """claude -p 를 JSON 출력으로 불러 {text, model, turns, tok} 를 돌려준다 (실패하면 None, 이유는 claude_error()).
    tools: None = CLI 기본, "" = 도구 없이 글만, "Read,Grep,Glob" = 읽기만(작업 폴더 cwd 와 add_dirs 안에서만 — 미리 허락을 주지 않으므로 그 밖은 거절된다).
    system: 시스템 프롬프트로 줄 글(Claude Code 의 기본 시스템 프롬프트를 대신한다). 글자 하나까지 같은 시스템 프롬프트는 마지막으로 쓴 뒤 1시간 동안
      캐시에서 읽혀 그 부분의 값이 1/10 이 된다 — 물음마다 같은 긴 배경(원고·자료)은 여기에, 달라지는 물음은 prompt 에.
      (prompt 앞에 붙이면 캐시에 쓰기만 하고 다시 읽히지 않는다: 쓰는 값은 2배다. 재어 봄 2026-10-01)
    model 은 CLI 가 실제로 쓴 모델 이름 — 별칭 'opus' 가 어느 판을 가리키는지는 CLI 판에 달렸다. tok = {in: 읽은 토큰, cached: 그중 캐시에서 읽은 것}
    job: 이름을 주면 도는 동안 claude_cancel(job) 으로 끊을 수 있고, 끊기면 {cancelled: True, text: ""} 를 돌려준다(오류로 적지 않는다).
    images: 그림 파일 경로들 — Claude 는 Read 도구로 읽으므로 여기서는 쓰지 않고, 엔진이 Codex 면 -i 로 첨부한다(그림 색인·수식 색인·도식).
    attach: [(이름, 그림 경로)] — 물음과 같은 메시지에 그림으로 붙인다(2026-12-30, 연구 노트에 넣은 PDF 의 쪽). Read 로 하나씩 열면 그때마다 문맥 전체를 다시 읽는다. Codex 는 images 로 받은 것을 본다."""
    if engine() == "codex":
        return codex_run(prompt, timeout=timeout, model=model, effort=effort, tools=tools, cwd=cwd, add_dirs=add_dirs, system=system, job=job, images=images)
    exe = find_claude()
    if not exe:
        return None
    args = [exe, "-p", "--model", model, "--output-format", "stream-json", "--verbose"] + (["--effort", effort] if effort else [])   # stream-json: 줄마다 사건 하나 — 끝의 result 줄이 옛 json 출력과 같고, rate_limit_event 줄이 구독 사용량을 알려 준다
    extra = (["--tools", tools] if tools is not None else []) + [x for d in add_dirs for x in ("--add-dir", d)] + ["--strict-mcp-config"]   # MCP 서버·커넥터를 붙이지 않는다(쓰지 않는데 도구 설명만 10만 토큰)
    kw = dict(_no_window(), cwd=cwd or claude_cwd())
    env = claude_env()
    if env:
        kw["env"] = env   # 전용 계정 폴더
    sysf = None
    try:
        if system:
            sysd = os.path.join(tempfile.gettempdir(), "athenaeum_claude_sys")
            os.makedirs(sysd, exist_ok=True)
            sysf = os.path.join(sysd, "%d_%d.txt" % (os.getpid(), time.time_ns()))   # 호출마다 다른 이름 (동시에 여러 개를 묻는다)
            with io.open(sysf, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(system)
            extra += ["--system-prompt-file", sysf]
        data, pics = prompt.encode("utf-8"), _attach_blocks(attach)
        if pics:      # 그림이 있으면 첫 메시지를 JSON 한 줄로 — 그림이 먼저, 물음이 뒤
            extra += ["--input-format", "stream-json"]
            data = (json.dumps({"type": "user", "message": {"role": "user", "content": pics + [{"type": "text", "text": prompt}]}}, ensure_ascii=False) + "\n").encode("utf-8")
        rc, out, err = _claude_proc(args + extra, data, timeout, kw, job)
        if job and claude_cancelled(job):
            return {"cancelled": True, "text": ""}   # 「취소」 로 끊긴 호출
        if rc != 0 and extra and re.search(r"unknown option|unrecognized", (err + out).lower()) and "unrecognized_model" not in out:
            rc, out, err = _claude_proc(args, ((system or "") + prompt).encode("utf-8"), timeout, kw, job)   # 옛 CLI: 옵션 없이, 배경은 물음 앞에
            if job and claude_cancelled(job):
                return {"cancelled": True, "text": ""}
        d, rl = _claude_stream(out)
        text = str(d.get("result") or "").strip()
        usage = d.get("modelUsage") or {}
        main = max(usage, key=lambda k: (usage[k] or {}).get("outputTokens", 0)) if usage else ""
        try:
            _usage_note(rl, main or model)
        except Exception:
            pass
        _note_claude(rc if not d.get("is_error") else 1, text or (json.dumps(d, ensure_ascii=False)[:1500] if d else out[-1500:]), err)   # 글이 없을 때 스트림 전체를 넘기지 않는다(첫 줄의 도구·명령 목록에 login 같은 낱말이 있다)
        if not text or d.get("is_error"):
            return None
        num = lambda u, k: int((u or {}).get(k) or 0)
        cached = sum(num(u, "cacheReadInputTokens") for u in usage.values())
        tin = cached + sum(num(u, "inputTokens") + num(u, "cacheCreationInputTokens") for u in usage.values())
        return {"text": text, "model": main, "turns": d.get("num_turns") or 1, "tok": {"in": tin, "cached": cached} if tin else None, "usage": claude_usage()["windows"] if rl else None}
    except Exception:
        return None
    finally:
        if sysf:
            try:
                os.remove(sysf)
            except OSError:
                pass


# ---------- 탐색 맵 정보 패널: 초록 찾기·요약·번역 캐시 ----------
def _brief_cache_path():
    return os.path.join(MAPS_DIR, "탐색요약.json")


def _load_brief_cache():
    try:
        return json.load(io.open(_brief_cache_path(), encoding="utf-8")) if os.path.exists(_brief_cache_path()) else {}
    except Exception:
        return {}


def _save_brief_cache(cache):
    try:
        os.makedirs(MAPS_DIR, exist_ok=True)
        with io.open(_brief_cache_path(), "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def extract_abstract_from_pdf(name):
    """보유 PDF 첫 2쪽에서 초록만. Elsevier 는 'a b s t r a c t' 로 띄어 찍으므로 그것도 잡는다. 못 찾으면 ''."""
    path = os.path.join(ARCHIVE, os.path.basename(name))
    if not os.path.exists(path):
        return ""
    try:
        import fitz
        doc = fitz.open(path)
        text = "\n".join(doc[i].get_text() for i in range(min(2, len(doc))))
        doc.close()
    except Exception:
        return ""
    t = re.sub(r"[ \t]+", " ", text)
    m = re.search(r"(?is)\b(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t)\b[\s:.\-–]*\n?(.{200,4000}?)"   # \s* — 낱말마다 줄을 바꾸는 옛 Elsevier PDF 는 'a\n b\n s…' (2026-10-19)
                  r"(?:\n\s*(?:keywords?|key words|index terms|1\.?\s+introduction|introduction\b|©|nomenclature|article info|\d\.\s+introduction))", t)
    if not m:
        return ""
    return re.sub(r"\s*\n\s*", " ", m.group(1)).strip()[:2500]


def _elsevier_key():
    import mapper
    return (mapper.settings().get("elsevier_api_key") or "").strip()


def scopus_abstract(doi, key=None):
    """Scopus 초록 API — 무료 키로 모든 출판사 논문의 초록이 온다(ScienceDirect 기사 API 는 기관 밖에서 403). 없으면 ''."""
    import requests as rq
    key = key or _elsevier_key()
    doi = (doi or "").replace("https://doi.org/", "").replace("http://doi.org/", "").strip()
    if not key or not doi:
        return ""
    try:
        r = rq.get("https://api.elsevier.com/content/abstract/doi/" + doi, params={"httpAccept": "application/json"},
                   headers={"X-ELS-APIKey": key, "Accept": "application/json", "User-Agent": "Athenaeum/0.9"}, timeout=20)
        if r.status_code != 200:
            return ""
        core = (r.json().get("abstracts-retrieval-response") or {}).get("coredata") or {}
        a = core.get("dc:description") or ""
        if isinstance(a, dict):
            a = a.get("$") or ""
        a = re.sub(r"\s+", " ", str(a)).strip()
        if a.lower().startswith("abstract"):
            a = a[8:].strip()
        return a[:2500] if len(a) > 80 else ""
    except Exception:
        return ""


def _abs_cache_path():
    return os.path.join(MAPS_DIR, "초록캐시.json")


def fill_abstracts_scopus(items, stage=None):
    """스마트 탐색 후보 중 초록이 없는 것(Elsevier 등)을 Scopus 로 채운다. DOI 별 캐시. 키가 없으면 아무것도 안 함. 채운 편수를 돌려준다."""
    key = _elsevier_key()
    if not key:
        return 0
    targets = [n for n in items if not n.get("abstract") and n.get("doi")]
    if not targets:
        return 0
    try:
        cache = json.load(io.open(_abs_cache_path(), encoding="utf-8")) if os.path.exists(_abs_cache_path()) else {}
    except Exception:
        cache = {}
    todo = []
    for n in targets:
        d = n["doi"].replace("https://doi.org/", "").strip().lower()
        if d in cache:
            n["abstract"] = cache[d]
        else:
            todo.append((n, d))
    filled = sum(1 for n in targets if n.get("abstract"))
    if todo:
        if stage:
            stage("2/3 초록 보강 중 (Scopus, {}편)".format(len(todo)))
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            for (n, d), a in zip(todo, ex.map(lambda t: scopus_abstract(t[1], key), todo)):
                cache[d] = a   # 없으면 '' 도 기억해 같은 논문을 매번 다시 묻지 않는다
                if a:
                    n["abstract"] = a
                    filled += 1
        try:
            os.makedirs(MAPS_DIR, exist_ok=True)
            with io.open(_abs_cache_path(), "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
        except Exception:
            pass
    return filled


def find_abstract(doi, owned):
    """OpenAlex 에 초록이 없을 때: 보유 PDF → Scopus(키가 있으면, 모든 출판사) → Crossref → Semantic Scholar. 없으면 ''."""
    import requests as rq
    doi = (doi or "").replace("https://doi.org/", "").replace("http://doi.org/", "").strip()
    hdr = {"User-Agent": "Athenaeum/0.9 (https://github.com/hiyunsang/Athenaeum)"}
    if owned:
        a = extract_abstract_from_pdf(owned)
        if a:
            return a
    if not doi:
        return ""
    a = scopus_abstract(doi)
    if a:
        return a
    try:   # Crossref (JATS 태그 제거)
        r = rq.get("https://api.crossref.org/works/" + doi, headers=hdr, timeout=15)
        if r.status_code == 200:
            a = re.sub(r"<[^>]+>", " ", (r.json().get("message") or {}).get("abstract") or "")
            a = re.sub(r"\s+", " ", a).strip()
            if len(a) > 80:
                return a[:2500]
    except Exception:
        pass
    try:   # Semantic Scholar
        r = rq.get("https://api.semanticscholar.org/graph/v1/paper/DOI:" + doi, params={"fields": "abstract"}, headers=hdr, timeout=15)
        if r.status_code == 200:
            a = (r.json().get("abstract") or "").strip()
            if len(a) > 80:
                return a[:2500]
    except Exception:
        pass
    return ""


def locate_in_pdf(name, passage):
    """한국어 요약 구절 -> 근거가 되는 원문 영어 문장과 페이지."""
    pages = pdf_pages_text(name)
    listing = "\n".join("[p{}] {}".format(i + 1, t) for i, t in enumerate(pages))[:60000]
    res = ask_claude_json(
        "아래는 논문의 페이지별 원문이다. 주어진 한국어 요약 구절이 근거하는 원문 문장을 찾아라.\n"
        "- 원문 문장은 해당 페이지 텍스트에서 '글자 그대로' 복사해라 (검색에 쓰이므로 바꾸면 안 됨). 200자 이내, 한 문장 또는 연속 두 문장.\n"
        "- 정확히 대응하는 문장이 없으면 가장 가까운 문장을 택하고 confidence를 낮게.\n"
        "- JSON 한 줄만: {\"page\": 페이지번호, \"quote\": \"원문 문장\", \"confidence\": \"high|low\"}\n\n"
        "[요약 구절] " + passage[:600] + "\n\n[페이지별 원문]\n" + listing, timeout=180)
    return res


def answer_question(name, quote, question, history=None):
    """선택 구절 + 논문 원문 맥락으로 Claude에게 질문. 짧고 쉬운 답.
    history: 이어지는 질문(답글)일 때 앞선 문답 [(q, a), ...] (오래된 것부터)"""
    title = paper_header(name)
    pages = pdf_pages_text(name, per_page=2500)
    context = " ".join(pages)[:28000]
    hist = ""
    if history:
        hist = ("[이전 대화 - 이 질문은 여기에 이어지는 후속 질문이다. 앞 내용을 반복하지 말고 이어서 답하라]\n"
                + "\n".join("Q: " + q[:600] + "\nA: " + a[:1200] for q, a in history[-4:]) + "\n\n")
    return claude_text(
        "당신은 기계가공 분야 논문을 함께 읽어주는 연구 조교다. 아래 논문 원문을 근거로 질문에 한국어로 답하라.\n"
        "답변 스타일 (중요):\n"
        "- 3~6문장, 쉬운 말로, 핵심만. 현학적 표현·불필요한 배경 설명 금지. 필요하면 bullet 최대 3개.\n"
        "- 전문용어는 영어 병기. 논문에 근거가 있으면 '(p.N)' 표시, 논문에 없는 일반 지식이면 그렇다고 한 마디.\n"
        "- 마지막에 '더 자세히: …' 한 줄로 파고들 수 있는 방향 하나만 제시.\n\n"
        "[논문] " + title + "\n"
        + ("[선택한 구절] " + quote[:800] + "\n" if quote else "")
        + hist + "[질문] " + question + "\n\n[논문 원문(일부)]\n" + context, timeout=240)


CAP_LINE = re.compile(r"^\s*(fig\.?|figure|table|scheme|그림|표)\s*\.?\s*\d", re.I)


_LIST_LINE = re.compile(r"^\s*\d+(\.\d+)*\.?\s+\S|(\.\s*){3,}\s*\d{1,4}\s*$|…\s*\d{1,4}\s*$")


def _join_lines(lines):
    """블록 안의 줄들을 한 문단으로. 줄 끝 하이픈은 단어를 이어 붙이고, 나머지는 공백으로.
    단, 목차·번호 목록처럼 줄마다 항목인 블록은 줄바꿈을 살린다 (한 문단으로 뭉개면 읽을 수 없다)."""
    items = [t.strip() for t in lines if t.strip()]
    if not items:
        return ""
    listish = len(items) >= 3 and sum(1 for t in items if _LIST_LINE.search(t)) >= len(items) * 0.6
    if listish:
        return "\n".join(re.sub(r"(\.\s*){3,}\s*(\d{1,4})\s*$", r" … \2", " ".join(t.split())) for t in items)
    out = ""
    for t in items:
        if out.endswith("-") and re.match(r"^[a-z]", t):
            out = out[:-1] + t
        else:
            out = (out + " " + t) if out else t
    return " ".join(out.split())


def _merge_rects(rects, pad=6.0):
    """겹치거나 맞닿은 사각형들을 하나로 합친다 (흩어진 벡터 조각 → 그림 한 덩어리)."""
    boxes = [list(r) for r in rects]
    changed = True
    while changed and len(boxes) > 1:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] - pad < b[2] and b[0] - pad < a[2] and a[1] - pad < b[3] and b[1] - pad < a[3]:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    boxes.pop(j)
                    changed = True
                    break
            if changed:
                break
    return boxes


def _inside(bb, box, frac=0.6):
    """글자 상자가 그림 영역 안에 frac 이상 들어가 있나"""
    ix = max(0.0, min(bb[2], box[2]) - max(bb[0], box[0]))
    iy = max(0.0, min(bb[3], box[3]) - max(bb[1], box[1]))
    area = max(1e-6, (bb[2] - bb[0]) * (bb[3] - bb[1]))
    return (ix * iy) / area >= frac


_SYMFONT = re.compile(r"MT-Symbol|SymbolMT|(?:^|\+)Symbol|Greek")
_SYMBOL_MAP = str.maketrans("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
                            "αβχδεφγηιϕκλμνοπθρστυϖωξψζΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ")   # Adobe Symbol 인코딩: 'm' 자리가 μ, 'q' 가 θ, 'a' 가 α …


def _span_text(sp):
    """Symbol 글꼴(ToUnicode 가 없는 옛 PDF)의 짧은 라틴 글자는 그리스 글자다 — 'm' → μ (2026-10-24, 사용자: '번역할 때 μm 이 m 로').
    세 글자 넘는 라틴 글은 진짜 글로 보고 두며, 수식 글꼴(…Math…)은 인코딩이 달라 건너뛴다."""
    t = sp.get("text", "")
    if not t:
        return t
    font = sp.get("font", "") or ""
    if "Math" in font or not _SYMFONT.search(font) or len(t.strip()) > 3:
        return t
    return t.translate(_SYMBOL_MAP)


def pdf_blocks(name, draw=True):
    """페이지별 문단 목록. 각 문단 = {t, bbox, size, chars, in_fig, col} (읽기 순서로 정렬).
    draw=False: 벡터 그림을 훑지 않는다 — in_fig 가 필요 없는 곳(연구 노트에 넣은 PDF)용. 등고선이 빽빽한 논문은 그것만 16초가 걸린다 (2026-12-30)"""
    try:
        import pymupdf as fitz   # PyMuPDF 1.24+ 의 새 이름 (옛 이름 fitz 는 경고를 찍음)
    except ImportError:
        import fitz
    doc = fitz.open(os.path.join(ARCHIVE, name))
    pages = []
    for page in doc:
        width = float(page.rect.width) or 595.0
        page_area = float(page.rect.width) * float(page.rect.height)
        d = page.get_text("dict")
        figs = [tuple(b["bbox"]) for b in d["blocks"] if b.get("type") == 1]   # 삽입된 그림
        try:
            for dr in (page.get_drawings() if draw else ()):                    # 벡터 그림(상자·화살표·그래프)
                r = dr.get("rect")
                if r is not None and (r.x1 - r.x0) * (r.y1 - r.y0) > 900:
                    figs.append((r.x0, r.y0, r.x1, r.y1))
        except Exception:
            pass
        figs = [f for f in _merge_rects(figs)
                if 5000 < (f[2] - f[0]) * (f[3] - f[1]) < page_area * 0.6]      # 너무 작거나 페이지 전체인 건 제외
        blocks = []
        for b in d["blocks"]:
            if b.get("type") != 0:
                continue
            sizes = {}
            linfo = []   # (줄 글자, x0, bbox)
            for ln in b.get("lines", []):
                txt = "".join(_span_text(sp) for sp in ln.get("spans", []))   # Symbol 글꼴의 'm' → μ
                for sp in ln.get("spans", []):
                    k = round(float(sp.get("size", 0)), 1)
                    sizes[k] = sizes.get(k, 0) + len(sp.get("text", ""))
                if txt.strip():
                    linfo.append((txt, float(ln["bbox"][0]), tuple(ln["bbox"])))
            if not linfo:
                continue
            # 일부 PDF(옛 Elsevier 등)는 낱말 하나하나를 따로 line 으로 준다. 그대로 두면 낱말마다
            # '들여쓴 줄'로 보여 문장마다 문단이 끊긴다 → 같은 줄(같은 baseline, 오른쪽으로 이어짐)을 먼저 합친다
            merged = []
            for txt, x0, bb in linfo:
                if merged:
                    pt, px0, pbb = merged[-1]
                    if abs(bb[1] - pbb[1]) <= 2.0 and bb[0] >= pbb[2] - 2.0:
                        merged[-1] = (pt + txt, px0, (pbb[0], min(pbb[1], bb[1]), bb[2], max(pbb[3], bb[3])))
                        continue
                merged.append((txt, x0, bb))
            linfo = merged
            # 저널 PDF 는 문단 첫 줄을 들여쓴다: 블록 안에서 들여쓴 줄(앞 줄이 문장부호로 끝남)을 새 문단의 시작으로 본다.
            # 기준은 최솟값이 아니라 '가장 흔한 왼쪽 끝'(줄 하나가 튀어나와도 흔들리지 않게)
            lefts = {}
            for _, x0, _ in linfo:
                k = round(x0)
                lefts[k] = lefts.get(k, 0) + 1
            bx0 = min(x0 for _, x0, _ in linfo)
            if lefts:
                common = max(lefts.items(), key=lambda kv: (kv[1], -kv[0]))[0]
                if common - bx0 <= 3:      # 가장 흔한 왼쪽이 최소와 거의 같을 때만 신뢰 (아니면 조각난 블록)
                    bx0 = common
            groups = [[linfo[0]]]
            for prev, cur in zip(linfo, linfo[1:]):
                if cur[1] - bx0 > 9 and re.search(r"[.!?:]\s*$", prev[0]):
                    groups.append([])
                groups[-1].append(cur)
            size = max(sizes.items(), key=lambda kv: kv[1])[0] if sizes else 0.0
            for g in groups:
                t = _join_lines([x[0] for x in g])
                if not t:
                    continue
                bb = (min(x[2][0] for x in g), min(x[2][1] for x in g), max(x[2][2] for x in g), max(x[2][3] for x in g))
                blocks.append({"t": t, "bbox": bb, "chars": len(t), "size": size, "in_fig": any(_inside(bb, f) for f in figs)})
        pages.append({"blocks": blocks, "half": width * 0.5})
    doc.close()
    # 2단 편집 여부는 문서 전체로 판단한다. 한 페이지만 보면 그림 조각이 많은 쪽에서 잘못 판정된다
    solid = [(b, pg["half"]) for pg in pages for b in pg["blocks"] if b["chars"] >= 80 and not b["in_fig"]]
    right = sum(1 for b, half in solid if b["bbox"][0] > half)
    two_col = len(solid) >= 4 and right >= len(solid) * 0.25
    out = []
    for pg in pages:
        for b in pg["blocks"]:
            b["col"] = 1 if (two_col and b["bbox"][0] > pg["half"]) else 0
        out.append(sorted(pg["blocks"], key=lambda b: (b["col"], b["bbox"][1], b["bbox"][0])))
    return out


_MU_UNITS = r"(m|N|s|J|W|A|L|g|rad|mol)"


def fix_mu_glyphs(text, decide_on=None):
    """PDF 글꼴이 μ 를 다른 글자로 꺼낸 것을 되돌린다(2026-10-24, 사용자: '번역할 때 종종 μm 이 m 로'): 옛 Elsevier(AdvPSMP 글꼴)는 'l' 로('28 lm'),
    Symbol 글꼴은 'm' 으로('4.4 m m'). 그런 꼴이 문서에 둘 이상일 때만(영어에 'lm'·'m m' 낱말은 없다). decide_on 이 있으면 판정은 그 글로, 고침은 text 에."""
    probe = decide_on if decide_on is not None else text

    def ok(m, s):   # 1000 이상(1040 lm 은 LED 의 루멘)·조명 문맥은 μ 가 아니다
        try:
            if float(m.group(1)) >= 1000:
                return False
        except ValueError:
            return False
        return not re.search(r"\bLEDs?\b|(?i:lamp|light|lumin|illumin|lux)", s[max(0, m.start() - 25):m.start()])   # 'annealed' 가 LED 에 걸리지 않게 대소문자 구분

    def count(pat, s):
        return sum(1 for m in re.finditer(pat, s) if ok(m, s))

    def sub(pat, s, mark):
        return re.sub(pat, lambda m: (m.group(1) + " " + mark + m.group(2)) if ok(m, s) else m.group(0), s)
    if count(r"(\d+(?:\.\d+)?)\s?lm\b", probe) >= 2:
        text = sub(r"(\d+(?:\.\d+)?)\s?l" + _MU_UNITS + r"\b", text, "μ")
        text = re.sub(r"(?<![A-Za-z\d])l(m|N|s)\b(?!\s*[/(])", r"μ\1", text)   # 'lm-scale' 처럼 홀로 선 것 ('lm/W'·'lm (' 는 루멘)
    if count(r"(\d+(?:\.\d+)?)\s?m m\b", probe) >= 2:
        text = sub(r"(\d+(?:\.\d+)?)\s?m " + _MU_UNITS + r"\b", text, "μ")
    return text


def pdf_body_and_asides(name):
    """(본문, 곁텍스트). 곁텍스트 = 그림 안 글자·캡션·표·각주·러닝헤드 등 본문 흐름에 끼면 안 되는 것.
    본문은 문단(블록) 단위로 빈 줄로 구분되므로, 이후 문장 분할이 문단 구조를 그대로 살린다."""
    pages = pdf_blocks(name)
    cnt = {}
    for blocks in pages:
        for b in blocks:
            cnt[b["size"]] = cnt.get(b["size"], 0) + b["chars"]
    if not cnt:
        return "", ""
    body_size = max(cnt.items(), key=lambda kv: kv[1])[0]
    body, aside = [], []
    in_nomen = False   # 기호표(Nomenclature)는 페이지 맨 위 상자로 들어가 본문 문장을 끊는다 → 곁텍스트로
    eq_dir = os.path.join(GEN_DIR, "수식", os.path.splitext(name)[0])
    eq_doc = None      # 수식 크롭용 PDF (필요할 때만 연다)
    eq_n = 0
    last_eq = None     # 직전 수식 {"pi", "col", "bbox", "path"} - 붙어 있는 수식 조각(여러 줄 수식, 식 번호)을 한 그림으로 합침

    def _eq_render(pi, bbox, path, col=0, two_col=False):
        """수식 자리를 그림으로. 가로는 그 단(column) 전체 폭으로 잘라 좌변·식 번호까지 담고, 세로는 블록 높이에 여유 3pt"""
        nonlocal eq_doc
        try:
            import pymupdf as fitz   # PyMuPDF 1.24+ 의 새 이름 (옛 이름 fitz 는 경고를 찍음)
        except ImportError:
            import fitz
        if eq_doc is None:
            eq_doc = fitz.open(os.path.join(ARCHIVE, name))
        page = eq_doc[pi]
        W = page.rect.width
        if two_col:
            x0, x1 = (W * 0.045, W * 0.5 - 2) if col == 0 else (W * 0.5 + 2, W * 0.955)
        else:
            x0, x1 = W * 0.045, W * 0.955
        r = fitz.Rect(min(x0, bbox[0] - 4), bbox[1] - 3, max(x1, bbox[2] + 4), bbox[3] + 3) & page.rect
        page.get_pixmap(clip=r, dpi=220, alpha=False).save(path)

    body_src = []      # body 항목마다 (pi, col, bbox) — 수식 바로 앞에 글로 먼저 들어간 조각('K'·'Va =')을 되가져오려고 (수식 표식은 None)

    def _frag(t):
        """수식 곁에 떨어진 글자 조각인가 — 짧고 진짜 낱말이 없다 ('m2' 'K' 'd' 'Va =' 't+ − t− = δmax'). 2026-11-07(Piquard 2024): 이런 조각이 debris 판정에 안 걸려 글로 남아
        번역이 'm₂' 처럼 옮겼고, 사이에 끼어 last_eq 를 끊어 한 식이 그림 둘로 갈리거나(식 23 좌변·우변) 같은 줄이 두 번 잘렸다(식 28)"""
        return len(t) <= 24 and not re.search(r"[A-Za-z]{4,}", t) and not CAP_LINE.match(t)

    def _near(a, b):
        """두 상자가 세로로 겹치거나 10pt 안에 있다"""
        return a[1] - b[3] < 10 and b[1] - a[3] < 10

    def _union(a, b):
        return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))

    for pi, blocks in enumerate(pages):
        two_col_page = any(x.get("col") == 1 for x in blocks)
        for b in blocks:
            t = b["t"]
            if _NOMEN.match(t):
                in_nomen = True
            elif in_nomen and len(t) > 150 and len(re.findall(r"\.\s", t)) >= 2:
                in_nomen = False   # 다시 보통 산문이 나오면 기호표 끝
            toks = t.split()
            alpha = sum(1 for c in t if c.isalpha())
            tiny = sum(1 for w in toks if len(w) <= 2)
            debris = len(t) < 120 and (alpha < len(t) * 0.5 or                        # 기호·숫자가 절반 넘는 짧은 줄
                                       (len(toks) >= 3 and tiny >= len(toks) * 0.6))  # 한두 글자 토막만 늘어선 줄
            # 작은 글꼴은 곁텍스트(캡션·표·각주). 단 1~2쪽의 긴 산문은 초록·키워드이므로 본문에 남긴다
            # (표 칸도 길 수 있으므로 길이만으로 판단하면 안 된다 - 실제로 6.5pt 1754자 표가 본문에 섞였던 적 있음)
            small = b["size"] < body_size * 0.95 and not (pi <= 1 and len(t) >= 200)
            # 수식으로 볼 조건: 부스러기이면서 수학 기호나 식 번호 '(12)' 가 있고, 이메일·주소·DOI 같은 서지 줄이 아닐 때
            looks_eq = bool(re.search(r"[=+−±×÷√∑∫≈≤≥∂∆∇α-ωΑ-Ω^]|\(\d{1,2}\)\s*$", t)) \
                and "@" not in t and "http" not in t and not re.search(r"\b(University|Department|Institute|Received|Accepted|Keywords)\b", t)
            words4 = len(re.findall(r"[A-Za-z]{4,}", t))   # 진짜 단어 수: 표 행('Size of machined area …')은 많고 수식은 적다
            bb = b["bbox"]
            is_eq = debris and looks_eq and not small and words4 <= 3 and not b["in_fig"] and not in_nomen and not CAP_LINE.match(t) and body
            if not is_eq and last_eq and last_eq["pi"] == pi and last_eq["col"] == b.get("col") and not b["in_fig"] and not small and not in_nomen \
                    and _frag(t) and _near(bb, last_eq["bbox"]):
                # 수식 바로 곁에 떨어진 조각(분모 'm2'·근호 안 'K'·미분 'd') — 글이 아니라 그 수식의 일부. 같은 그림에 담고 글에서는 뺀다
                # (글로 두면 번역에 'm₂' 가 남고, last_eq 가 끊겨 이어지는 줄이 딴 그림이 된다)
                try:
                    u = _union(last_eq["bbox"], bb)
                    last_eq["bbox"] = list(u)
                    _eq_render(pi, u, last_eq["path"], b.get("col", 0), two_col_page)
                    continue
                except Exception:
                    pass
            if is_eq:
                # 본문 흐름 속 수식(기호 조각): 글자로는 깨지니 PDF 에서 그 자리를 그림으로 잘라 제자리에 둔다
                try:
                    os.makedirs(eq_dir, exist_ok=True)
                    if last_eq and last_eq["pi"] == pi and last_eq["col"] == b.get("col") and bb[1] - last_eq["bbox"][3] < 10:
                        # 바로 아래(또는 옆에) 이어지는 조각 → 같은 그림에 합침 (여러 줄 수식, 좌변, 식 번호)
                        u = _union(last_eq["bbox"], bb)
                        last_eq["bbox"] = list(u)
                        _eq_render(pi, u, last_eq["path"], b.get("col", 0), two_col_page)
                    else:
                        u = tuple(bb)
                        # 바로 위에 떨어진 조각('K'·'Va ='·'d')이 글로 먼저 들어갔으면 되가져와 그림에 담는다
                        while body and body_src[-1] is not None and body_src[-1][0] == pi and body_src[-1][1] == b.get("col") and _frag(body[-1]) and _near(body_src[-1][2], u):
                            u = _union(u, body_src[-1][2]); body.pop(); body_src.pop()
                        eq_n += 1
                        fname = "p%d_%d.png" % (pi + 1, eq_n)
                        path_ = os.path.join(eq_dir, fname)
                        _eq_render(pi, u, path_, b.get("col", 0), two_col_page)
                        body.append("[[EQ:%s]]" % fname); body_src.append(None)
                        last_eq = {"pi": pi, "col": b.get("col"), "bbox": list(u), "path": path_}
                    continue
                except Exception:
                    aside.append(t); continue
            if b["in_fig"] or small or debris or in_nomen or CAP_LINE.match(t):
                aside.append(t)
            else:
                body.append(t); body_src.append((pi, b.get("col"), tuple(bb)))
                last_eq = None
    # 단·페이지 경계에서 갈린 문단 잇기: 앞이 문장부호로 끝나지 않고 뒤가 소문자로 시작하면 한 문단
    joined = []
    for t in body:
        prev = joined[-1].rstrip() if joined else ""
        if prev and not re.search(r"[.!?:;]$", prev) and re.match(r"^[a-z(\[]", t) and not t.startswith("[[EQ:") and not prev.startswith("[[EQ:"):
            joined[-1] = (prev[:-1] + t) if prev.endswith("-") else (prev + " " + t)
        else:
            joined.append(t)
    def toc_split(t):
        """점선 목차가 한 덩어리로 뭉쳐 있으면 항목별 목록으로 쪼갠다. 목차가 아니면 None"""
        parts = re.split(r"(?:\.\s*){3,}", t)
        if len(parts) < 4:
            return None
        ents, title = [], parts[0].strip()
        for nxt in parts[1:]:
            m = re.match(r"\s*(\d{1,4})\s*(.*)$", nxt, re.S)
            if not m or not title:
                break
            ents.append("- %s … %s" % (" ".join(title.split()), m.group(1)))
            title = m.group(2).strip()
        return "\n".join(ents) if len(ents) >= 3 else None

    joined = [(toc_split(t) or t) for t in joined]
    # 목차 항목이 한 줄씩 따로 문단이 되면 읽기 어렵다 → 잇달아 나오는 목차 줄은 하나의 목록으로 묶는다
    toc_like = lambda x: len(x) < 220 and re.search(r"(\.\s*){3,}\s*\d{1,4}\s*$", x) is not None
    out, run = [], []
    def flush_run():
        if not run:
            return
        if len(run) >= 3:
            out.append("\n".join("- " + re.sub(r"(\.\s*){3,}\s*(\d{1,4})\s*$", r" … \2", x) for x in run))
        else:
            out.extend(run)
        del run[:]
    for t in joined:
        if toc_like(t):
            run.append(t)
        else:
            flush_run()
            out.append(t)
    flush_run()
    joined = out
    body_t, aside_t = "\n\n".join(joined), "\n\n".join(aside)
    try:
        both = body_t + "\n\n" + aside_t
        body_t, aside_t = fix_mu_glyphs(body_t, both), fix_mu_glyphs(aside_t, both)   # μ 가 'l'·'m ' 로 깨진 글꼴 되돌리기 (판정은 문서 전체로)
    except Exception:
        pass
    return body_t, aside_t


def paper_text(name):
    """생성용 원문. 본문(문단 구분 유지) 뒤에 그림 캡션·표를 따로 모은다.
    PyMuPDF 가 없거나 실패하면 예전 방식(pypdf 페이지별 추출)으로 되돌아간다."""
    try:
        body, aside = pdf_body_and_asides(name)
    except Exception:
        body, aside = "", ""
    if len(body.strip()) < 500:
        from pypdf import PdfReader
        reader = PdfReader(os.path.join(ARCHIVE, name))
        if reader.is_encrypted:
            reader.decrypt("")
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    if aside.strip():
        body += "\n\nFigures and Tables\n\n" + aside
    return body


def pdf_pages_text_raw(name):
    """줄바꿈을 유지한 페이지별 원문 (캡션 추출용)."""
    from pypdf import PdfReader
    reader = PdfReader(os.path.join(ARCHIVE, name))
    if reader.is_encrypted:
        reader.decrypt("")
    return [(p.extract_text() or "") for p in reader.pages]


CAP_START = re.compile(r"^\s*(Fig\.?|Figure|Table)\s*(\d+)\s*[.:|]?\s*(.*)$", re.I)


_CAP_REF = re.compile(r"^(?:fig\.?|figure|table)\s*\d+\s*(?:\(|[a-z]|\s+(?:shows?|illustrates?|presents?|depicts?|compares?|summari[sz]es?|and|to|in)\b)", re.I)


def extract_captions(name):
    """캡션 = 'Fig. N.'/'Table N' 으로 시작하는 문단 블록. PyMuPDF 블록·글꼴 크기로 본문 참조('Fig. 1(c) shows…')와 구분한다.
    (예전 방식은 줄 첫머리만 봐서 본문 참조 문장을 캡션으로 잡는 일이 있었다)"""
    try:
        pages = pdf_blocks(name)
    except Exception:
        pages = None
    if pages:
        cnt = {}
        for blocks in pages:
            for b in blocks:
                cnt[b["size"]] = cnt.get(b["size"], 0) + b["chars"]
        body_size = max(cnt.items(), key=lambda kv: kv[1])[0] if cnt else 0
        caps = {}
        for pi, blocks in enumerate(pages):
            for b in blocks:
                t = " ".join(b["t"].split())
                m = CAP_START.match(t)
                if not m or len(m.group(3)) <= 8:
                    continue
                kind = "table" if m.group(1).lower().startswith("t") else "fig"
                n = int(m.group(2))
                is_ref = bool(_CAP_REF.match(t))
                small = b["size"] < body_size * 0.97
                capstyle = bool(re.match(r"^(?:fig\.?|figure|table)\s*\d+\s*[.:]\s*[A-Z(]", t, re.I))
                score = (2 if capstyle else 0) + (1.5 if small else 0) - (3 if is_ref else 0) + min(len(t), 300) / 300.0
                if score < 1:
                    continue
                key = (kind, n)
                if key not in caps or score > caps[key][0]:
                    caps[key] = (score, {"kind": kind, "n": n, "page": pi + 1, "en": m.group(3).strip()[:500]})
        return [caps[k][1] for k in sorted(caps)]
    caps = {}
    for pi, page in enumerate(pdf_pages_text_raw(name)):
        lines = page.splitlines()
        i = 0
        while i < len(lines):
            m = CAP_START.match(lines[i])
            if m and len(m.group(3)) > 8:
                kind = "table" if m.group(1).lower().startswith("t") else "fig"
                n = int(m.group(2))
                text = m.group(3).strip()
                j = i + 1
                while j < len(lines) and len(text) < 450 and lines[j].strip() and not CAP_START.match(lines[j]):
                    text += " " + lines[j].strip()
                    j += 1
                key = (kind, n)
                if key not in caps or len(text) > len(caps[key]["en"]):
                    caps[key] = {"kind": kind, "n": n, "page": pi + 1, "en": text[:500]}
                i = j
            else:
                i += 1
    return [caps[k] for k in sorted(caps)]


def captions_path(name):
    return os.path.join(GEN_DIR, os.path.splitext(name)[0] + ".캡션.json")


def get_captions(name):
    """캡션 한국어 번역 (캐시). 없으면 Claude로 한 번에 번역."""
    p = captions_path(name)
    cached = load_json(p, None)
    if cached is not None:
        return cached
    caps = extract_captions(name)
    if not caps:
        data = {"captions": []}
    else:
        listing = "\n".join("[{}] {} {}: {}".format(i, "Table" if c["kind"] == "table" else "Fig.", c["n"], c["en"])
                            for i, c in enumerate(caps))
        res = ask_claude_json(
            "아래 논문 그림/표 캡션들을 한국어로 번역하라. " + GLOSSARY_RULE +
            " 각 항목을 번호 그대로 매핑해 JSON 한 줄만: {\"ko\": {\"0\": \"...\", \"1\": \"...\"}}\n\n" + listing, timeout=240)
        ko = (res or {}).get("ko", {}) if isinstance(res, dict) else {}
        for i, c in enumerate(caps):
            c["ko"] = ko.get(str(i), "")
        data = {"captions": caps}
    os.makedirs(GEN_DIR, exist_ok=True)
    save_json(p, data)
    return data


def job_view(job):
    """화면에 보낼 작업 상태: 상태·단계·경과 시간(초)·오류."""
    v = {"status": job.get("status", "running"), "stage": job.get("stage", "")}
    if job.get("error"):
        v["error"] = job["error"]
    t = job.get("t_start") or job.get("t0")
    if t and v["status"] == "running":
        v["elapsed"] = int(time.time() - t)
        v["waiting"] = "t_start" not in job
    # 진행률: 구간 완료 수(done/total) 또는 단계 문구의 'k/n'. 남은 시간(eta)은 지금까지의 속도로 추정 (화면 진행 막대용)
    done, total = job.get("done"), job.get("total")
    if not total:
        m = re.search(r"(\d+)\s*/\s*(\d+)", v["stage"] or "")
        if m:
            done, total = int(m.group(1)), int(m.group(2))
    if total:
        v["done"], v["total"] = int(done or 0), int(total)
        if v.get("elapsed") and done:
            v["eta"] = int(v["elapsed"] / done * (total - done)) + int(job.get("eta_extra", 0))
    if job.get("phase"):
        v["phase"] = job["phase"]
    if job.get("auto"):   # 자동 번역(autotr)이 띄운 작업 — 홈의 진행 중 패널이 표시한다
        v["auto"] = True
        v["by"] = job.get("by") or ""
    return v


# ---------- 탐색 기록 (2026-10-07, 사용자: '기존에 탐색했던 거 기록 같은 거 해서 다시 열어볼 수 있게') ----------
# 끝난 스마트 탐색은 서버 메모리(_jobs)에만 있어 재시작하면 사라지고 화면은 마지막 하나만 기억했다. 끝날 때마다 관련맵\탐색기록\<id>.json 으로 남기고(최근 80개), _목록.json 에 요약을 둔다.
HIST_DIR = os.path.join(MAPS_DIR, "탐색기록")
_HIST_LOCK = threading.Lock()


def _hist_index():
    return load_json(os.path.join(HIST_DIR, "_목록.json"), None) or {"items": []}


def smart_history_save(q, year, result, replan=False, keep=80):
    os.makedirs(HIST_DIR, exist_ok=True)
    hid = time.strftime("%Y%m%d_%H%M%S") + "_" + hashlib.md5((q + "|" + str(year)).encode("utf-8")).hexdigest()[:6]
    items = [it for g in result.get("groups", []) for it in g["items"]]
    meta = {"id": hid, "q": q, "year": year, "t": time.time(), "intent": str(result.get("intent") or "")[:200], "n": len(items),
            "owned": sum(1 for it in items if it.get("owned")), "excluded": result.get("excluded") or 0,
            "journals": [(j.get("abbr") or j.get("name", "")[:16]) for j in (result.get("journals") or [])[:4]],
            "groups": [str(g.get("name") or "")[:30] for g in result.get("groups", [])[:6]], "replan": bool(replan)}
    with _HIST_LOCK:
        save_json(os.path.join(HIST_DIR, hid + ".json"), {"meta": meta, "result": result})
        idx = _hist_index()
        idx["items"] = [meta] + [m for m in idx.get("items") or [] if m.get("id") != hid]
        for old in idx["items"][keep:]:
            try:
                os.remove(os.path.join(HIST_DIR, old["id"] + ".json"))
            except OSError:
                pass
        idx["items"] = idx["items"][:keep]
        save_json(os.path.join(HIST_DIR, "_목록.json"), idx)
    return hid


def smart_history_get(hid):
    hid = re.sub(r"[^A-Za-z0-9_]", "", str(hid or ""))
    return load_json(os.path.join(HIST_DIR, hid + ".json"), None) if hid else None


def _smart_lite(result):
    """폰 화면에 보낼 탐색 결과 — 맵(노드·선·유사도, 결과의 절반)을 뺀다. 논문 목록과 초록은 그대로"""
    return {k: v for k, v in (result or {}).items() if k != "map"}


def smart_history_delete(hid):
    hid = re.sub(r"[^A-Za-z0-9_]", "", str(hid or ""))
    if not hid:
        return False
    with _HIST_LOCK:
        try:
            os.remove(os.path.join(HIST_DIR, hid + ".json"))
        except OSError:
            pass
        idx = _hist_index()
        idx["items"] = [m for m in idx.get("items") or [] if m.get("id") != hid]
        save_json(os.path.join(HIST_DIR, "_목록.json"), idx)
    return True


def _run_smart_safe(q, year, key, plan=None):
    try:
        _run_smart(q, year, key, plan)
        job = _jobs.get(key)
        if job and job.get("status") == "done" and any(g.get("items") for g in job["result"].get("groups") or []):   # 한 편도 못 찾은 검색(AI 를 못 불러 계획이 없을 때 흔하다)은 기록에 남기지 않는다
            try:
                job["hid"] = smart_history_save(q, year, job["result"], replan=bool(plan))   # 기록의 id — 폰 화면이 끝난 검색을 기록으로 다시 연다
            except Exception:
                pass
    except Exception as e:
        _jobs[key] = {"status": "error", "error": str(e)[:200]}


def classify_with_claude(title, kw, front, groups):
    """Claude에게 논문의 '실제 연구 주제' 라벨만 고르게 한다. 실패하면 None. (엔진이 Codex 면 GPT 가 — claude_text 가 가른다)"""
    if not engine_exe():
        return None
    real = label_groups(groups); meta = label_meta(dict(groups))
    lines = []
    for g, ls in real.items():
        anno = [l + (" (주의: " + LABEL_NOTES[l] + ")" if l in LABEL_NOTES else "") for l in ls]
        subs = _tree_names(meta["트리"].get(g, []))
        lines.append("[" + g + "]" + ((" (하위 분류: " + ", ".join(subs) + ")") if subs else "") + " " + ", ".join(anno))
    catalog = "\n".join(lines)
    editable = [g for g in real if g not in meta["고정"]]
    prompt = (
        "당신은 기계가공(machining) 분야 논문 분류 전문가다. 아래 논문에 붙일 라벨을 "
        "카탈로그에서 고르라.\n\n규칙:\n"
        "- 카탈로그에 있는 라벨만, 논문이 '실제로 연구·사용한 것'만 고른다.\n"
        "- 각 라벨마다 본문에서 근거가 되는 구절을 짧게 인용해야 한다. "
        "근거 구절을 본문에서 직접 찾을 수 없으면 그 라벨은 붙이지 마라.\n"
        "- 서론에서 언급만 한 주제, 비교 대상으로 스친 재료·방법은 절대 넣지 않는다.\n"
        "- 재료 라벨은 논문이 실제로 가공/해석한 재료만. 여러 재료를 모두 실험했다면 모두 포함.\n"
        "- 각 라벨의 (주의: ...) 조건을 반드시 지켜라.\n"
        "- 카탈로그에 없지만 이 논문의 '핵심 대상'인 것(실제로 가공·해석한 재료, 실제로 쓴 공정·방법, 주된 현상)이 있으면 new 에 제안하라. "
        "조건: 구체적 개념(예: Copper, Inconel 625, Laser-assisted machining), 카탈로그 라벨의 동의어·상위개념·표기 변형이 아닐 것, 영어 단수 Title Case, 최대 2개, "
        "group 은 " + "/".join(editable) + " 중 하나, parent 는 그 묶음의 하위 분류 이름(있을 때만). 확신이 없으면 제안하지 마라.\n"
        "- 답은 JSON 한 줄만: {\"labels\": [{\"label\": \"...\", \"evidence\": \"본문 근거 구절\"}], \"new\": [{\"label\": \"...\", \"group\": \"...\", \"parent\": \"\", \"evidence\": \"...\"}]}\n\n"
        "[라벨 카탈로그]\n" + catalog + "\n\n"
        "[논문 제목] " + title + "\n"
        "[저자 키워드] " + (kw or "(없음)") + "\n"
        "[본문 앞부분]\n" + front
    )
    try:
        out = claude_text(prompt, timeout=240, model="opus") or ""
        m = re.search(r"\{.*\}", out, re.S)
        data = json.loads(m.group(0))
        items = data.get("labels", [])
        valid = set(sum(real.values(), []))
        picked = []
        for it in items:
            name = it.get("label") if isinstance(it, dict) else it
            if name in valid and name not in picked:
                picked.append(name)
        # 새 라벨 제안 → 체계에 추가하고 이 논문에도 붙임 (사용자 결정 2026-09-06: 구리처럼 없던 재료가 나오면 알아서 금속 아래 생기게)
        for name in apply_new_labels(data.get("new") or [], title):
            if name not in picked:
                picked.append(name)
        return picked if picked else None
    except Exception:
        return None


def _set_stage(key, stage, started=False):
    job = _jobs.get(key)
    if job and job.get("status") == "running":
        job["stage"] = stage
        if started:
            job["t_start"] = time.time()


def run_generation(name, kind, ext=None):
    key = (name, kind)
    _jobs.setdefault(key, {"status": "running"})
    _jobs[key]["t0"] = time.time()
    try:
        if kind == "map":
            _set_stage(key, "대기 중 (맵은 한 번에 하나)")
            with _map_sem:
                _set_stage(key, "시작", started=True)
                _run_map(name, ext)
        else:
            _set_stage(key, "대기 중 (요약·번역 동시 3개)")
            with _gen_sem:
                _set_stage(key, "본문 추출 중", started=True)
                _run_generation(name, kind)
            if kind == "translation":
                _eq_drop(name)            # 번역이 새로 쓰였으니 옛 수식 색인(그림 이름·문장 번호가 다르다)은 버리고
                eq_build_start(name)      # 번역이 끝나면 수식 전사도 바로 (사용자 2026-11-07: '전사는 무조건')
        _jobs.pop(key, None)
        return
    except subprocess.TimeoutExpired:
        _jobs[key] = {"status": "error", "error": "시간 초과 (40분) - 논문이 너무 긴 듯"}
    except Exception as e:
        _jobs[key] = {"status": "error", "error": str(e)[:300]}


def archive_title_index(tags):
    import mapper
    out = {}
    for f, t in tags.items():
        out[mapper.norm_title(t.get("title") or parse_name(f)["title"])] = f
    return out


def _run_map(name, ext=None):
    """ext가 있으면 보관소에 없는 외부 논문({id,title,doi})을 시드로 맵 생성."""
    import mapper
    key = (name, "map")

    def prog(stage):
        job = _jobs.get(key)
        if job and job.get("status") == "running":
            job["stage"] = stage

    with _lock:
        tags = load_json(TAGS_PATH, {})
    archive_titles = archive_title_index(tags)
    dois = []
    if ext:
        title = ext.get("title", "")
        if ext.get("doi"):
            dois = [ext["doi"].replace("https://doi.org/", "")]
    else:
        title = tags.get(name, {}).get("title") or parse_name(name)["title"]
        # PDF에서 DOI를 뽑아 검색 대신 직접 조회 (검색 API 속도 제한 회피)
        try:
            cands, _ = intake.extract_doi_candidates(os.path.join(ARCHIVE, name))
            for c in cands[:2]:
                for v in intake.doi_variants(c):
                    if v not in dois:
                        dois.append(v)
        except Exception:
            pass
    data = mapper.build_map(title, archive_titles, progress=prog, dois=dois[:5])
    os.makedirs(MAPS_DIR, exist_ok=True)
    save_json(gen_path(name, "map"), data)


def _run_generation(name, kind):
    from pypdf import PdfReader
    reader = PdfReader(os.path.join(ARCHIVE, name))
    if reader.is_encrypted:
        reader.decrypt("")
    text = paper_text(name)
    if kind == "summary":
        text = re.sub(r"\[\[EQ:[^\]]+\]\]\n*", "", text)   # 요약에는 수식 그림 자리를 넣지 않는다
    if len(text.strip()) < 500:
        raise RuntimeError("이 PDF는 글자를 추출할 수 없습니다 (스캔본인 듯)")
    if not engine_exe():
        raise RuntimeError(engine_missing_msg())
    out = generate_document(name, kind, text)
    os.makedirs(GEN_DIR, exist_ok=True)
    with open(gen_path(name, kind), "w", encoding="utf-8") as f:
        f.write(out)
    if kind == "translation":   # 어느 판의 파이프라인이 언제 만들었나 (자동 번역의 기록·옛 판 가르기의 재료, 2026-11-08)
        try:
            save_json(tr_info_path(name), {"v": TR_V, "t": time.time(), "by": (_jobs.get((name, kind)) or {}).get("by") or "user", "engine": engine(), "chars": len(out)})
        except Exception:
            pass


def _claude(prompt, timeout=900):
    """claude -p 실행(엔진이 Codex 면 codex exec). 실패 시 원인이 담긴 RuntimeError."""
    if engine() == "codex":
        if not find_codex():
            raise RuntimeError(CODEX_MISSING_MSG)
        r = codex_run(prompt, timeout=timeout, model="opus", tools="")
        if not r or not r.get("text"):
            raise RuntimeError(claude_error() or "GPT(Codex) 응답 없음")
        return r["text"]
    exe = find_claude()
    if not exe:
        raise RuntimeError(CLAUDE_MISSING_MSG)
    r = subprocess.run([exe, "-p", "--model", "opus", "--output-format", "text"],
                       input=prompt.encode("utf-8"), capture_output=True, timeout=timeout, **_claude_kw())
    out = r.stdout.decode("utf-8", "replace").strip()
    errtxt = r.stderr.decode("utf-8", "replace").strip()
    _note_claude(r.returncode, out, errtxt)
    if r.returncode != 0 or not out:
        msg = (errtxt or out)[:300]
        low = msg.lower()
        if "authenticate" in low or "login" in low or "oauth" in low:
            msg = "명령줄 로그인이 필요합니다: 터미널에서 claude 입력 → /login 입력 → 브라우저 로그인"
        elif "limit" in low or "usage" in low:
            msg = "Claude 구독 사용량 한도에 걸린 듯합니다 - 잠시 후 다시 시도"
        raise RuntimeError(msg or "Claude 응답 없음")
    return out


def split_chunks(text, size):
    """문단/문장 경계에서 size자 안팎으로 나눈다."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=[A-Z0-9][^\n]{0,60}\n)", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if len(p) > size:  # 아주 긴 문단은 문장 단위로
            for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", p):
                if len(cur) + len(s) > size and cur:
                    chunks.append(cur); cur = ""
                cur += (" " if cur else "") + s
            continue
        if len(cur) + len(p) > size and cur:
            chunks.append(cur); cur = ""
        cur += ("\n\n" if cur else "") + p
    if cur:
        chunks.append(cur)
    return chunks


# 목차 항목 줄: '2.1. Introduction . . . . 134' / 'References . . . . 160'
_TOC_LINE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\.?\s+)?[A-Za-z(][^\n]*?(?:\s*\.){3,}\s*\d{1,4}\s*$")
# 머리부에서 버릴 저널 잡정보 줄
_FRONT_NOISE = [re.compile(p, re.I) for p in (
    r"Contents lists available at", r"journal homepage", r"^\s*https?://", r"^\s*www\.", r"^\s*\d{4}-\d{3}[\dX]/",
    r"E-mail address", r"Corresponding author", r"Crown Copyright", r"^\s*©", r"All rights reserved", r"^\s*Copyright ©",
    r"^\s*Contents\s*$")]  # 원문의 'Contents' 제목 줄은 버리고 우리가 모은 목차 블록의 제목만 남김
_NOMEN = re.compile(r"^\s*(Abbreviations?|Nomenclatures?|List of symbols?|Notations?|Symbols)\b", re.I)


def remove_running_heads(text):
    """페이지마다 반복되는 머리말/꼬리말 줄(저널명·저자 러닝헤드)을 지운다."""
    lines = text.split("\n")
    def key(l):  # 페이지 번호만 다른 러닝헤드('... 88 (2015) 131–164 161')도 같은 줄로 보기 위해 숫자를 지움
        return re.sub(r"\d+", "#", " ".join(l.split()))
    cnt = {}
    for l in lines:
        k = key(l)
        if len(k) >= 20:
            cnt[k] = cnt.get(k, 0) + 1
    rep = {k for k, c in cnt.items() if c >= 3}
    return "\n".join(l for l in lines if key(l) not in rep)


def _toc_title(line):
    t = re.sub(r"(?:\s*\.){3,}\s*\d{1,4}\s*$", "", line).strip()
    t = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", t)
    return " ".join(t.split()).lower()


def prepare_chunks(text, size):
    """머리부(제목·저자·초록·목차·약어)를 한 구간으로 묶고, 본문은 size 단위로 나눈다.
    목차·약어표가 구간 경계에 걸려 '목차 (계속)'처럼 쪼개지는 것을 막는다.
    PDF에서 목차가 두 페이지에 걸쳐 약어 각주와 섞여 나와도 목차 줄만 모아 한 블록으로 정리한다.
    반환: (chunks, has_front)"""
    text = remove_running_heads(text)
    lines = text.split("\n")
    head = lines[:400]  # 머리부는 앞 400줄 안에 있음
    toc_idx = [i for i, l in enumerate(head) if _TOC_LINE.match(l)]
    nomen_idx = [i for i, l in enumerate(head) if _NOMEN.match(l)]
    start = (toc_idx[-1] + 1) if toc_idx else 0
    body_start = None
    if toc_idx:  # 목차 첫 항목의 제목이 본문 소제목으로 다시 나오는 줄 = 본문 시작
        key = " ".join(_toc_title(lines[toc_idx[0]]).split()[:3])
        for i in range(start, min(len(lines), start + 250)):
            l = " ".join(lines[i].split()).lower()
            if key and re.match(r"^1\.?\s", l) and key in l and not _TOC_LINE.match(lines[i]):
                body_start = i
                break
    if body_start is None:  # '1. Introduction' / 'Introduction' 줄
        for i in range(start, min(len(lines), start + 250)):
            l = lines[i].strip()
            if len(l) < 100 and not _TOC_LINE.match(l) and re.match(r"^(1\.?\s+[A-Z]|Introduction\b)", l):
                body_start = i
                break
    has_nomen = any(i < (body_start or 0) for i in nomen_idx)
    has_abs = body_start is not None and any(re.match(r"^\s*a\s?b\s?s\s?t\s?r\s?a\s?c\s?t\b", l, re.I) for l in lines[:body_start])
    # 머리부(제목·저자·초록·키워드·목차·약어)를 따로 한 구간으로: 목차/약어표/초록 중 하나라도 있으면
    if body_start is None or body_start < 5 or (len(toc_idx) < 3 and not has_nomen and not has_abs):
        return split_chunks(text, size), False
    tocset = set(toc_idx)
    toc = [re.sub(r"(?:\s*\.){3,}\s*(\d{1,4})\s*$", r" … \1", " ".join(lines[i].split())) for i in toc_idx]
    out, inserted = [], False
    for i in range(body_start):
        if i in tocset:
            if not inserted:
                out.append("\nContents\n" + "\n".join(toc) + "\n")
                inserted = True
            continue
        if any(p.search(lines[i]) for p in _FRONT_NOISE):
            continue
        out.append(lines[i])
    front = "\n".join(out).strip()
    body = "\n".join(lines[body_start:])
    front_chunks = split_chunks(front, size) if len(front) > size * 1.6 else [front]
    return front_chunks + split_chunks(body, size), True


_ABBR_END = re.compile(r"(?:\b(?:al|Fig|Figs|Eq|Eqs|Ref|Refs|vs|No|Dr|Prof|approx|ca|cf|i\.e|e\.g)|\b[A-Z])\.$")


def split_paragraphs_en(text):
    """문단 목록. 각 문단은 문장 목록 → [[문장, 문장], [문장], ...]"""
    return _split_en(text, keep_paragraphs=True)


def split_sentences_en(text):
    """영문 구간을 문장 목록으로 (문단 구분 없이 평평하게)."""
    return [s for para in _split_en(text, keep_paragraphs=True) for s in para]


def _split_en(text, keep_paragraphs=False):
    """영문 구간을 문장으로 나눈다. 문단/제목 줄 경계는 항상 끊고, 문장 끝(. ! ?) 뒤 대문자·괄호·따옴표에서 끊음.
    'et al.'·'Fig.' 같은 약어 뒤는 안 끊음. keep_paragraphs=True 면 문단별로 묶어서 돌려준다."""
    out = []
    # 줄 끝 하이픈으로 갈린 단어 이어붙이기, 그 외 줄바꿈은 공백. 빈 줄·짧은 제목 줄은 문단 경계
    paras, cur = [], []
    for line in text.split("\n"):
        t = line.strip()
        if not t:
            if cur: paras.append(cur); cur = []
            continue
        # 제목 줄: '2.3. Theoretical models …' (번호 뒤 대문자 단어). '90 nm to 200 nm' 같은 수치 줄은 제목이 아님
        is_head = (bool(re.match(r"^\d+(?:\.\d+)*\.?\s+[A-Z][A-Za-z]", t)) and len(t) < 110
                   and not re.search(r"[.,;:]$", t) and not re.match(r"^\d+(?:\.\d+)?\s*(nm|µm|um|mm|cm|GPa|MPa|kHz|Hz|rpm|K|N|%)\b", t))
        # 목록 항목(- 로 시작)은 한 줄이 한 항목이므로 따로 문단으로 둔다 (그러지 않으면 목차가 한 줄로 뭉친다)
        if is_head or re.match(r"^[-•]\s", t):
            if cur: paras.append(cur); cur = []
            paras.append([t]); continue
        cur.append(t)
    if cur: paras.append(cur)
    # 페이지·단 경계에서 문장이 잘리는 것 방지: 앞 문단이 문장부호로 끝나지 않고 다음 문단이 소문자로 시작하면 이어붙인다
    merged = []
    for para in paras:
        if merged and para and not re.search(r"[.!?:;]\s*$", merged[-1][-1]) and re.match(r"^[a-z(\[]", para[0]):
            merged[-1].extend(para)
        else:
            merged.append(list(para))
    paras = merged
    for lines in paras:
        joined = ""
        for t in lines:
            if joined.endswith("-") and re.match(r"^[a-z]", t): joined = joined[:-1] + t
            else: joined = (joined + " " + t) if joined else t
        start, sents = 0, []
        for m in re.finditer(r"[.!?](?=\s+[A-Z(\[\u201c\"]|\s*$)", joined):
            i = m.start()
            if _ABBR_END.search(joined[max(0, i - 8):i + 1]) or i - start < 15:
                continue
            sents.append(joined[start:i + 1].strip()); start = i + 1
        rest = joined[start:].strip()
        if rest: sents.append(rest)
        sents = [x for x in sents if x]
        if sents: out.append(sents)
    return out if keep_paragraphs else [s for para in out for s in para]


def number_chunks(chunks, name):
    """번역용: 구간마다 문장에 [sN] 번호를 붙인 텍스트와, N → {t: 원문 문장, p: 페이지(0부터)} 표를 만든다.
    쪽은 문장을 다 모은 뒤 pagealign.assign 으로 한꺼번에(글자만 남겨 견주고, 후보가 여럿이면 앞뒤 차례에 맞는 쪽) — 전에는 문장 앞 60/35/20자를
    쪽마다 찾아 처음 맞는 쪽으로 두어 띄어쓰기·하이픈이 다르면 비고(서재 평균 16%) 짧은 머리는 엉뚱한 쪽에 맞았다(2026-11-08, 원문 따라가기 오류의 뿌리).
    이미 만든 정렬표는 tools/realign_pages.py 가 같은 함수로 다시 맞춘다."""
    try:
        raw_pages = pdf_pages_text_raw(name)
    except Exception:
        raw_pages = []
    numbered, table, order, n, pid = [], {}, [], 0, 0
    for ch in chunks:
        paras = []
        for para in split_paragraphs_en(ch):
            pid += 1
            marked = []
            for sent in para:
                n += 1
                table[str(n)] = {"t": sent, "p": None, "para": pid}
                order.append(str(n))
                marked.append("[s%d] %s" % (n, sent))
            paras.append(" ".join(marked))   # 같은 문단 문장은 한 줄에 이어서
        numbered.append("\n\n".join(paras) if paras else ch)
    if raw_pages and order:
        try:
            for k, p in zip(order, pagealign.assign([table[k]["t"] for k in order], raw_pages)):
                table[k]["p"] = p
        except Exception as e:
            log("정렬표 쪽 맞추기 실패 (%s): %s" % (name[:40], e))
    return numbered, table


def rebuild_paragraphs(text, table):
    """번역문의 문단을 원문대로 다시 묶는다: 문장 번호 → 원문 문단 번호(table[n]["para"]).
    Claude 가 문장마다 줄을 바꿨든 붙였든 상관없이 원문 문단 구조가 나온다. 제목·목록·표·수식 표식 줄은 그대로 둔다."""
    para_of = {k: v.get("para") for k, v in table.items()}
    if not any(p is not None for p in para_of.values()):
        return text
    out, buf, cur = [], [], None

    def flush():
        if buf:
            out.append(" ".join(x.strip() for x in buf if x.strip()))
        del buf[:]

    for line in text.split("\n"):
        st = line.strip()
        if not st:
            continue
        if st.startswith(("#", "- ", "* ", "[[EQ:", "**", "|", "---")):
            flush(); out.append(st); cur = None
            continue
        for part in re.split(r"(?=\[s\d+\])", st):
            if not part.strip():
                continue
            m = re.match(r"\[s(\d+)\]", part)
            pid = para_of.get(m.group(1)) if m else None
            if pid is None:              # 번호 없는 조각은 현재 문단에 붙인다
                buf.append(part); continue
            if cur is not None and pid != cur:
                flush()
            cur = pid
            buf.append(part)
    flush()
    return "\n\n".join(out)


def align_path(name):
    return os.path.join(GEN_DIR, os.path.splitext(name)[0] + ".번역.정렬.json")


TR_V = 3   # 번역 파이프라인의 판 — 3: 쪽 맞춤(pagealign)·수식 곁 조각·μm 되살림이 든 판 (2026-11-08). .번역.정보.json 에 적어 둔다(정보용 — 자동 번역의 '옛 판' 은 날짜로 가른다, autotr.py)


def tr_info_path(name):
    """번역을 만든 때·판·누가(사용자 ↻ · 공부 prep · 자동 번역) — 번역\\<stem>.번역.정보.json"""
    return os.path.join(GEN_DIR, os.path.splitext(name)[0] + ".번역.정보.json")


def oldnum_path(name):
    """번역을 다시 만들었을 때 옛 문장 번호 → 새 번호 대응표 — 번역\\<stem>.번역.옛번호.json (autotr 이 적는다)"""
    return os.path.join(GEN_DIR, os.path.splitext(name)[0] + ".번역.옛번호.json")


GLOSSARY_RULE =("표준 한국어 기술 용어를 쓰고(feed rate → 이송 속도, microstructure → 미세 조직, built-up edge → 구성인선, "
                 "surface integrity → 표면 무결성 — '표면 집적도'·'표면 완전성' 이 아니다; "
                 "금속의 thermoplastic/thermo-plastic instability → 열소성 불안정 — 고분자의 '열가소성' 이 아니다; "
                 "hard turning → 하드 터닝, hard machining → 경질 가공 — '경면 선삭' 이 아니다; "
                 "uncut chip thickness → 미절삭 칩 두께, undeformed chip thickness → 미변형 칩 두께 — '비절삭' 은 specific cutting 에만; "
                 "rake face → 경사면, flank face → 여유면, flank wear → 여유면 마모; chip deflection → 편향 — '굴절' 이 아니다), "
                 "원문이 구별해 쓴 용어는 한국어도 구별해 옮긴다 — 영문을 살린다(orthogonal cutting → 직교 절삭, two-dimensional·2D cutting → 2차원 절삭; "
                 "work hardening → 가공 경화, strain hardening → 변형 경화; yield strength → 항복 강도, yield stress → 항복 응력; "
                 "Young's modulus → 영률, elastic modulus → 탄성 계수; equivalent → 등가, effective → 유효; ductile regime → 연성 영역, ductile mode → 연성 모드; "
                 "phase transformation → 상변태, phase transition → 상전이, phase change → 상변화; nose radius → 노즈 반경, edge radius → 날끝 반경; "
                 "ductile-to-brittle 과 brittle-to-ductile 의 차례도 원문대로). "
                 "중요 용어는 첫 등장 시 영어 병기. 직역투가 아닌 자연스러운 학술 문체.")


_chunk_sem = threading.BoundedSemaphore(12)  # 전체 동시 Claude 호출 8개 (구간 병렬 처리)


# 머리부 구간(제목·저자·초록·키워드·목차·약어) 전용 규칙
FRONT_RULE = ("- 이 구간은 논문 머리부다: 제목·저자(소속)·초록·키워드·목차·약어. 저널 정보·DOI·저작권·이메일 같은 서지 잡정보는 생략.\n"
              "- 논문 제목은 '**제목**: 한국어 번역 (원제)' 한 줄로만 쓰고 # 제목 줄은 만들지 마라 (문서 머리말은 따로 붙는다).\n"
              "- **초록(Abstract)은 반드시 '## 초록 (Abstract)' 제목 아래 한 문장도 빼지 말고 번역하라.** 빠뜨리면 안 된다.\n"
              "- 목차는 '## 목차 (Contents)' 아래에 원문 순서대로 **전부 한 목록**으로 (원문 번호 유지, 페이지 번호 생략). "
              "약어·기호표는 '## 약어 (Abbreviations)' 아래 '- 항목 : 설명' 으로 빠짐없이.\n")
# 모든 구간 공통: 잘린 자리에 표시를 남기지 말 것
CUT_RULE = ("- 구간 경계에서 잘린 문장·목록은 있는 부분만 자연스럽게 옮기고, '(계속)', '(연속)', '(이하 구간 이어짐)' 같은 표시는 절대 쓰지 마라. "
            "앞 구간에서 시작된 절이 이어지면 소제목을 다시 쓰지 말고 내용만 이어서 쓰라.\n")


def chunk_prompt(header, kind, i, n, ch, prev_src, front=False, mode="research"):
    is_sum = kind == "summary"
    if is_sum:
        # 요약은 논문 종류에 따라 다르게: 리뷰 = '무슨 내용이 어디에 있나' 안내, 연구 = '무엇을 해서 무엇을 봤나'. 독자는 저자가 아닌 석사 1년차.
        common = (
            "- 전문용어는 처음 나올 때 한 줄로 풀어 쓰고 영어를 병기하라. 이후엔 한국어 용어만.\n"
            "- 그림/표 캡션은 넣지 마라 (PDF 옆에 따로 표시됨). 본문이 그림을 참조하면 'Fig. N' 표기만 유지.\n"
            + CUT_RULE + "- 참고문헌 목록은 '(참고문헌 생략)'으로만 표시.\n- " + GLOSSARY_RULE + "\n"
            "- 요약 외 다른 말(인사, 안내)은 절대 쓰지 마라. 제목 줄도 쓰지 마라.\n")
        ctx = (("\n[직전 구간의 원문 끝부분 - 문맥 파악용, 요약하지 말 것]\n" + prev_src + "\n") if prev_src else "") + "\n[원문 구간]\n" + ch
        if mode == "review":
            return (
                "당신은 기계가공·재료 분야 리뷰 논문을 '이 리뷰에 무슨 내용이 어디에 있는지' 한눈에 보이게 안내하는 요약을 만드는 전문가다. "
                "아래는 논문 [" + header + "]의 {}/{} 구간이다.\n".format(i + 1, n) +
                "독자: 이 분야 석사 1년차. 목적: 이 리뷰가 어떤 주제들을 어떻게 다루는지 파악하고, 필요한 절만 골라 읽을 수 있게 한다. "
                "정보를 우겨 넣지 마라 - 개별 논문의 수치 나열은 실패다.\n"
                "규칙:\n- 원문의 대제목·소제목을 모두 유지 (## = 대제목, ### = 소제목, 원문 번호 유지). 소제목은 한국어로 옮기고 괄호에 원문 병기.\n"
                + (FRONT_RULE + "- 초록(Abstract)은 한 문장도 빼지 말고 충실히 번역하라.\n" if front else
                   "- 이 구간에 초록(Abstract)이 있으면 맨 앞에 '## 초록 (Abstract)' 아래 한 문장도 빼지 말고 충실히 번역하라.\n"
                   "- 첫 절(1. Introduction)은 이 리뷰의 범위·동기·구성을 쉬운 말로 한 문단(4~6문장).\n"
                   "- 그 외 각 절·소절마다 2~4문장: 이 절이 다루는 주제가 무엇인지(어떤 재료·공정·방법·현상), 어떤 종류의 연구들을 어떻게 정리했는지, "
                   "저자가 내리는 결론이나 쟁점이 무엇인지. 대표적인 결론 하나 정도만 수치와 함께. 필요하면 '- ' bullet 1~2개로 핵심 쟁점.\n"
                   "- 결론·향후 과제 절은 저자가 꼽는 핵심 결론과 남은 과제를 bullet 3~6개.\n"
                   "- 목차·약어·기호표 구간이 있으면 '- 항목 : 설명' 목록으로.\n")
                + common + ctx)
        return (
            "당신은 기계가공·재료 분야 연구 논문을 '무엇을 해서 무엇을 봤는지' 저자가 아닌 사람도 이해할 수 있게 요약하는 전문가다. "
            "아래는 논문 [" + header + "]의 {}/{} 구간이다.\n".format(i + 1, n) +
            "독자: 이 분야 석사 1년차. 목적: 이 논문이 무엇을 왜 했고 무엇을 알게 됐는지 이해하고, 정독할지 결정한다. "
            "정보를 우겨 넣지 마라 - 수치·인용번호·장비 모델명·부차적 조건을 나열하면 실패다.\n"
            "규칙:\n- 소제목은 원문의 ## 수준(1., 2., 3. …)만 쓰고 한국어로 옮겨 괄호에 원문 병기. ### 소절은 따로 제목을 달지 말고 상위 절 설명 안에 녹여 쓰라.\n"
            + (FRONT_RULE + "- 초록(Abstract)은 한 문장도 빼지 말고 충실히 번역하라.\n" if front else
               "- 이 구간에 초록(Abstract)이 있으면 맨 앞에 '## 초록 (Abstract)' 아래 한 문장도 빼지 말고 충실히 번역하라.\n"
               "- 서론(1.)은 문단을 따라 쉬운 말로 (원문의 50~60%): 배경, 기존 연구의 빈틈, 이 논문이 하려는 것.\n"
               "- 방법(재료·시험편·장비·조건·해석) 절은 '무엇을 어떻게 했는지' bullet 3~6개. 재현에 필요한 핵심 조건만.\n"
               "- 결과·고찰 절은 '무엇을 봤는지' 쉬운 말 한 문단(3~5문장) + 핵심 발견 bullet 2~4개 (가장 중요한 수치 1~2개를 왜 중요한지와 함께).\n"
               "- 결론 절은 저자의 주장을 bullet 3~5개.\n"
               "- 목차·약어·기호표 구간이 있으면 '- 항목 : 설명' 목록으로.\n")
            + common + ctx)
    return (
        "당신은 기계가공·재료 분야 논문 전문 번역가다. 아래는 논문 [" + header + "]의 "
        "{}/{} 구간이다. 한국어로 번역하라.\n".format(i + 1, n) +
        "규칙:\n- 단 한 문장도 누락·요약하지 말고 전부 순서대로 번역. 소제목은 ## 또는 ### (원문 번호 유지).\n"
        "- 수식·그림/표 번호는 원문 그대로, 그림/표 캡션도 번역 ('**Fig. N** - 번역').\n"
        + (FRONT_RULE if front else "") + CUT_RULE +
        "- 이 구간이 참고문헌 목록이면 '(참고문헌 생략)'만 출력.\n- " + GLOSSARY_RULE + "\n"
        "- '[[EQ:파일명]]' 표식은 원문 수식이 있던 자리(그림으로 넣음)다. 번역하거나 지우지 말고 그 줄을 표식 그대로 출력하라.\n"
        "- 아래 첨자·위 첨자는 <sub>…</sub>, <sup>…</sup> 로 써라 (예: R<sub>e</sub>, 10<sup>-3</sup>). 그 밖의 HTML 은 쓰지 마라.\n"
        "- 단위는 원문 그대로 옮긴다(μm 은 μm, nm 은 nm). 길이 단위를 바꾸거나(μm → m) 빠뜨리지 않는다. PDF 추출이 μ 글자를 깨뜨린 '28 lm'·'4.4 m m' 는 μm 로 바로잡는다. "
        "그 밖에 문맥(마이크로·나노 가공의 절삭 깊이·입자·거칠기)으로 μm 가 분명한데 원문이 '10 m' 로 보이면 '10 μm(원문 표기 m)' 으로 옮긴다.\n"
        "- 원문 문장마다 [s번호]가 붙어 있다. 번역문에서도 각 문장 앞에 같은 번호를 그대로 붙여라 (예: '[s12] 번역문'). "
        "번호를 빠뜨리거나 바꾸지 마라. 두 문장을 한 문장으로 합쳐 옮기면 '[s12][s13] 번역문'처럼 둘 다 붙이고, 한 문장을 둘로 나누면 둘 다 같은 번호를 붙여라. "
        "소제목·캡션 줄도 번호를 유지하라.\n"
        "- **원문의 문단 구조를 그대로 지켜라.** 같은 문단에 속한 문장들은 줄을 바꾸지 말고 이어 쓰고, 문단이 바뀔 때만 빈 줄을 넣어라. "
        "문장마다 줄을 바꾸면 안 된다.\n"
        "- 번역 외 다른 말은 절대 쓰지 마라. 제목 줄도 쓰지 마라.\n"
        + "\n[원문 구간 - 문장마다 번호]\n" + ch)


def _unit_guard(results, table):
    """번역이 μm 를 m 로 떨어뜨렸으면 되돌린다(2026-10-24): 원문 문장에 'X μm' 가 있는데 번역의 같은 번호 문장에 μ 없이 'X m' 만 있으면 μ 를 끼운다. → 고친 문장 수"""
    mk = re.compile(r"\[s(\d+)\]")
    fixed = 0
    for i, out in enumerate(results):
        if not out:
            continue
        parts = mk.split(out)        # [앞글, 번호, 글, 번호, 글, ...]
        if len(parts) < 3:
            continue
        ch_fixed = 0
        for j in range(1, len(parts), 2):
            sid, ko = parts[j], parts[j + 1]
            src = (table.get(sid) or {}).get("t", "") if isinstance(table, dict) else ""
            nums = re.findall(r"(\d+(?:\.\d+)?)\s?[µμ]m\b", src)
            if not nums or re.search(r"[µμ㎛]\s?m|마이크로", ko):
                continue
            new = ko
            for x in set(nums):
                new = re.sub(r"(?<![\d.])" + re.escape(x) + r"\s?m(?![a-zA-Z/²³])", x + " μm", new)
            if new != ko:
                parts[j + 1] = new
                ch_fixed += 1
        if ch_fixed:
            results[i] = "".join(p if k % 2 == 0 else "[s%s]" % p for k, p in enumerate(parts))
            fixed += ch_fixed
    return fixed


def generate_document(name, kind, text):
    """구간 단위로 Claude를 불러 요약(압축 번역) 또는 전문번역을 만든다. 구간은 4개씩 병렬."""
    header = paper_header(name)
    key = (name, kind)
    is_sum = kind == "summary"
    # 논문 종류: 라벨 'Review' 또는 제목의 review/survey/advances/perspectives → 리뷰 요약, 아니면 연구 요약
    with _lock:
        _t = load_json(TAGS_PATH, {}).get(name, {})
    _title = (_t.get("title") or parse_name(name)["title"] or "").lower()
    mode = "review" if is_review_paper(_title, _t.get("labels", []) + _t.get("suggested", [])) else "research"
    chunks, has_front = prepare_chunks(text, 14000 if is_sum else 6000)  # 요약은 절 단위로 크게, 번역은 6k  # 머리부(목차·약어)는 통째로 1구간
    n = len(chunks)
    align_table = None
    if not is_sum:  # 번역: 문장 번호를 붙여 보내고 번호표를 남긴다 (읽기 화면의 정확한 원문 위치 찍기용)
        chunks, align_table = number_chunks(chunks, name)
    results, errors, done = [None] * n, [], [0]
    label = "요약" if is_sum else "번역"
    job = _jobs.get(key)
    if job:  # 완성된 구간을 읽기 화면에서 미리 볼 수 있게 공유
        job["partial"] = results
        job["total"] = n
    _set_stage(key, "Claude {} 중 (0/{} 구간, 8개 동시)".format(label, n))
    if job:
        job["done"] = 0; job["phase"] = "chunks"; job["eta_extra"] = 25 if is_sum else 0  # 요약은 마지막 한줄요약 단계 ~25초

    def work(i):
        ch = chunks[i]
        prev_src = chunks[i - 1][-500:] if i and not (has_front and i == 1) else ""  # 본문 1구간엔 목차 꼬리를 문맥으로 주지 않음
        prompt = chunk_prompt(header, kind, i, n, ch, prev_src, front=(has_front and i == 0), mode=mode)
        try:
            with _chunk_sem:
                out = _claude(prompt)
                too_short = len(out) < len(ch) * (0.02 if is_sum else 0.35) and "참고문헌 생략" not in out
                if too_short:  # 뒤쪽을 건너뛴 듯하면 한 번 더
                    out2 = _claude(prompt)
                    if len(out2) > len(out):
                        out = out2
            results[i] = out
        except Exception as e:
            errors.append(e)
        done[0] += 1
        _set_stage(key, "Claude {} 중 ({}/{} 구간 완료, 8개 동시)".format(label, done[0], n))
        if job:
            job["done"] = done[0]

    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    if align_table is not None:
        # ---- 번호 검증·보정: Claude가 [sN] 표식을 빠뜨리거나 문장을 합치거나, 구간 전체 번호를 일정하게 밀어 쓴 경우를 고친다 ----
        # 문제가 없는 구간은 그대로 두므로 정상 결과의 동작은 바뀌지 않는다.
        _mk = re.compile(r"\[s(\d+)\]")
        _ref_line = re.compile(r"^\[\d+\]|^\d+\.\s+[A-Z][^\n]*\d{4}")

        def _is_refs(src):  # 줄의 40% 이상이 참고문헌 항목 꼴이면 참고문헌 구간으로 본다 ('(참고문헌 생략)'만 나오므로 번호 누락이 정상)
            lines = [l.strip() for l in src.split("\n") if l.strip()]
            return bool(lines) and sum(1 for l in lines if _ref_line.match(l)) >= 0.4 * len(lines)

        def _coverage(out, expected):  # 원문 번호 중 번역문에 남아 있는 비율
            got = {int(x) for x in _mk.findall(out)}
            return len(got & expected) / len(expected) if expected else 1.0

        repairs = []
        for i in range(n):
            _set_stage(key, "번호 검증·보정 중 ({}/{})".format(i + 1, n))
            src, out = chunks[i], results[i] or ""
            expected = {int(x) for x in _mk.findall(src)}
            if not expected:
                continue
            got = [int(x) for x in _mk.findall(out)]
            lo, hi = min(expected), max(expected)
            note = []
            # (1) 번호가 대부분 원문 범위 밖: 일정한 offset 으로 밀린 것이면 되돌리고, 아니면 범위 밖 번호만 지운다
            if got and sum(1 for g in got if g < lo or g > hi) >= 0.8 * len(got):
                best_d, best_c = 0, -1
                for d in range(-5, 6):
                    if d == 0:
                        continue
                    c = sum(1 for g in got if g + d in expected)
                    if c > best_c:
                        best_d, best_c = d, c
                if best_c >= 0.8 * len(got):
                    out = _mk.sub(lambda m: "[s%d]" % (int(m.group(1)) + best_d), out)
                    note.append("offset %+d" % best_d)
                else:
                    out = re.sub(r"\[s(\d+)\] ?", lambda m: m.group(0) if lo <= int(m.group(1)) <= hi else "", out)
                    out = re.sub(r" {2,}", " ", out)
                    note.append("범위 밖 번호 제거")
                results[i] = out
            # (2) 번호 누락이 많은 구간은 같은 프롬프트에 강조 문구를 붙여 한 번만 재시도 (참고문헌·부록(Figures and Tables) 구간은 제외)
            cov = _coverage(out, expected)
            if len(expected) >= 8 and cov < 0.6 and "Figures and Tables" not in src and not _is_refs(src):
                prev_src = chunks[i - 1][-500:] if i and not (has_front and i == 1) else ""
                prompt2 = (chunk_prompt(header, kind, i, n, src, prev_src, front=(has_front and i == 0), mode=mode)
                           + "\n\n중요: 원문의 [s번호] 표식을 하나도 빠뜨리지 말고 모든 문장에 붙여라. 번호는 절대 바꾸지 마라.")
                try:
                    with _chunk_sem:
                        out2 = _claude(prompt2)
                    cov2 = _coverage(out2, expected)
                    if cov2 > cov:
                        results[i] = out2
                        note.append("재시도(coverage %.2f→%.2f)" % (cov, cov2))
                    else:
                        note.append("재시도 효과 없음(coverage %.2f)" % cov)
                except Exception:
                    note.append("재시도 실패(coverage %.2f)" % cov)
            if note:
                repairs.append("구간 {} {}".format(i + 1, ", ".join(note)))
        try:
            nfix = _unit_guard(results, align_table)    # μm → m 으로 떨어진 문장 되살리기 (2026-10-24)
            if nfix:
                repairs.append("단위 μm 되살림 %d문장" % nfix)
        except Exception:
            pass
        if repairs:  # 보정 내역은 야간작업 기록에 한 줄 남긴다 (batch_generate.py 와 같은 시각 형식)
            try:
                with open(os.path.join(GEN_DIR, "야간작업_기록.txt"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%m-%d %H:%M:%S") + "  [번역] 번호 보정: " + name[:60] + " - " + ", ".join(repairs) + "\n")
            except Exception:
                pass
        try:
            os.makedirs(GEN_DIR, exist_ok=True)
            save_json(align_path(name), align_table)
        except Exception:
            pass
        # '[s10] ## 1. 서론' 처럼 번호가 소제목 기호 앞에 오면 마크다운 제목이 깨지므로 '## [s10] 1. 서론' 으로
        results = [re.sub(r"(?m)^(\[s\d+\](?:\[s\d+\])*)\s*(#{1,6}\s)", r"\2\1 ", r) for r in results]

        # '3.1. 잔류 스크래치 깊이'처럼 ## 없이 절 제목만 한 줄로 나온 것은 제목으로 승격
        # (짧고, 글자로 시작하고, 마침표·등호가 없는 번호 줄만. 수식 조각은 제외)
        def _promote(m):
            mk, num, title = m.group(1), m.group(2), m.group(3)
            if re.search(r"[.!?:,;]$", title) or len(title.split()) > 10:
                return m.group(0)
            return ("### " if "." in num else "## ") + mk + num + ". " + title
        results = [re.sub(r"(?m)^((?:\[s\d+\]\s*)*)(\d+(?:\.\d+){0,3})\.?[ \t]+([가-힣A-Za-z(][^\n=−¼\[]{1,60}?)[ \t]*$", _promote, r)
                   for r in results]
    # 구간 결과 정리: 구간이 만든 # 제목은 ##로 내림(문서 제목은 하나만), 참고문헌 구간마다 반복된 '(참고문헌 생략)'은 하나로
    results = [re.sub(r"^#\s+(?!#)", "## ", r, flags=re.M) for r in results]
    body = "\n\n".join(results)
    if align_table is not None:
        try:
            body = rebuild_paragraphs(body, align_table)   # 문단을 원문 문단 번호대로 다시 묶기 (Claude 줄바꿈과 무관)
        except Exception:
            pass
    if is_sum:  # 구간 경계에서 같은 절 소제목이 반복되면('## 5. … (연속)') 두 번째부터는 소제목 줄만 지움
        seen, kept = set(), []
        for line in body.split("\n"):
            m = re.match(r"^(#{2,3})\s+(\d+(?:\.\d+)*)\.?\s", line)
            if m:
                if m.group(2) in seen:
                    continue
                seen.add(m.group(2))
            kept.append(line)
        body = "\n".join(kept)
    body = re.sub(r"(?:\(참고문헌 생략\)\s*){2,}", "(참고문헌 생략)\n\n", body)
    # 참고문헌 표시는 문서 끝의 것 하나만 남김 (중간 구간에서 수식 덩어리를 참고문헌으로 오인해 찍는 경우 제거)
    last = body.rfind("(참고문헌 생략)")
    if last > 0:
        body = re.sub(r"\(참고문헌 생략\)\s*", "", body[:last]) + body[last:]
    if is_sum:
        _set_stage(key, "한줄 요약·핵심 정리 작성 중")
        if job:
            job["done"] = n; job["phase"] = "wrap"
        if mode == "review":
            wrap = ask_claude_json(
                "아래는 리뷰 논문 [" + header + "]의 구간별 요약 전체다. 이 분야 석사 1년차가 읽고 '이 리뷰에 무엇이 어디에 있는지' 알 수 있게 쉬운 한국어로 써라. "
                "전문용어는 풀어 쓰고 영어 병기.\n"
                "(1) overview: 이 리뷰가 무엇을 어떤 범위로 다루는지 2~3문장.\n"
                "(2) contents: '이 리뷰에서 찾을 수 있는 것' bullet 4~8개 - 각 bullet 은 '주제 (절 번호)' 꼴로, 무엇을 알 수 있는지 한 줄.\n"
                "(3) conclusions: 저자가 리뷰를 통해 내리는 핵심 결론·향후 과제 bullet 3~5개.\n"
                "(4) worth: 누가 어느 절을 읽으면 좋은지 1~2문장.\n"
                "(5) limits: 한계·주의점(발표 시점, 다루지 않는 범위 등) bullet 1~3개.\n"
                "다섯 키(overview, contents, conclusions, worth, limits)는 모두 채워라.\n" + GLOSSARY_RULE +
                "\nJSON 한 줄만: {\"overview\": \"...\", \"contents\": \"- ...\\n- ...\", \"conclusions\": \"- ...\", \"worth\": \"...\", \"limits\": \"- ...\"}\n\n" + body[:40000], timeout=400)
        else:
            wrap = ask_claude_json(
                "아래는 연구 논문 [" + header + "]의 구간별 요약 전체다. 이 분야 석사 1년차가 읽고 이해할 수 있는 쉬운 한국어로, 정독할지 결정하도록 써라. "
                "전문용어는 풀어 쓰고 영어 병기, 수치는 꼭 필요한 것만.\n"
                "(1) overview: 한줄 요약 2~3문장 - 무엇을 왜 했고 무엇을 알게 됐는지.\n"
                "(2) novelty: 노벨티와 기여 bullet 3~5개 - 기존 연구와 무엇이 다른지, 무엇을 새로 보였는지. 각 bullet 두 문장 이내.\n"
                "(3) results: 핵심 결과 bullet 3~5개 - 무엇을 봤는지, 가장 중요한 수치 포함.\n"
                "(4) worth: 누가 언제 읽으면 좋은지 1~2문장.\n"
                "(5) limits: 한계·주의점 bullet 1~3개.\n"
                "다섯 키(overview, novelty, results, worth, limits)는 모두 채워라.\n" + GLOSSARY_RULE +
                "\nJSON 한 줄만: {\"overview\": \"...\", \"novelty\": \"- ...\\n- ...\", \"results\": \"- ...\", \"worth\": \"...\", \"limits\": \"- ...\"}\n\n" + body[:40000], timeout=400)
        # 판단에 필요한 것을 맨 위에, 본문(초록·서론·절별 설명)은 구분선 아래
        head = "# (요약) " + header + "\n\n"
        tail = ""
        if wrap:
            def sec(title, key):
                return ("## " + title + "\n" + wrap[key].strip() + "\n\n") if wrap.get(key) else ""
            head += sec("한줄 요약", "overview")
            if mode == "review":
                head += sec("이 리뷰에서 찾을 수 있는 것", "contents") + sec("저자의 핵심 결론", "conclusions")
            else:
                head += sec("노벨티와 기여", "novelty") + sec("핵심 결과", "results")
            head += sec("읽을 가치", "worth") + sec("한계", "limits")
            if not (wrap.get("novelty") or wrap.get("contents")) and wrap.get("closing"):  # 예전 형식 호환
                tail = "\n\n## 핵심 정리 및 시사점\n" + wrap["closing"].strip()
        head += "---\n\n"
        return head + body + tail
    return "# (전문번역) " + header + "\n\n" + body


VIEW_PAGE = """<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">
<title>__TITLE__</title><style>
body { font-family: 'Malgun Gothic', sans-serif; margin: 0; color: #222; }
#bar { position: sticky; top: 0; background: #fff; border-bottom: 1px solid #ddd;
       padding: 8px 16px; font-size: 13px; color: #777; display: flex; gap: 16px; }
#bar a { color: #3b5bd6; text-decoration: none; }
#wrap { display: flex; height: calc(100vh - 38px); }
#doc { flex: 1; overflow-y: auto; padding: 10px 34px 60px; line-height: 1.75; }
#doc h2 { border-bottom: 2px solid #3b5bd6; padding-bottom: 4px; margin-top: 34px; }
#pdf { flex: 1; display: none; border-left: 1px solid #ccc; }
#pdf iframe { width: 100%; height: 100%; border: 0; }
.on #pdf { display: block; }
</style></head><body>
<div id="bar">__KIND_LABEL__ · <a href="javascript:history.back()">← 목록으로</a>
<a href="#" id="tg">📄 원문 PDF 나란히 보기</a></div>
<div id="wrap"><div id="doc">불러오는 중...</div><div id="pdf"></div></div>
<script>
const tg = document.getElementById('tg'), wrap = document.getElementById('wrap');
tg.onclick = (e) => {
  e.preventDefault();
  if (!wrap.classList.contains('on')) {
    if (!document.querySelector('#pdf iframe')) {
      const f = document.createElement('iframe');
      f.src = '/pdf?file=__FILE_Q__';
      document.getElementById('pdf').appendChild(f);
    }
    wrap.classList.add('on'); tg.textContent = 'PDF 닫기';
  } else { wrap.classList.remove('on'); tg.textContent = '📄 원문 PDF 나란히 보기'; }
};
fetch('/api/gentext?file=__FILE_Q__&kind=__KIND__').then(r => r.text()).then(md => {
  let h = md.replace(/&/g,'&amp;').replace(/</g,'&lt;');
  h = h.replace(/^### (.*)$/gm,'<h3>$1</h3>').replace(/^## (.*)$/gm,'<h2>$1</h2>')
       .replace(/^# (.*)$/gm,'<h2>$1</h2>')
       .replace(/\\*\\*([^*]+)\\*\\*/g,'<b>$1</b>')
       .replace(/^- (.*)$/gm,'<li>$1</li>').replace(/\\n\\n/g,'</p><p>');
  document.getElementById('doc').innerHTML = '<p>'+h+'</p>';
});
</script></body></html>"""


FONT_DIR = os.path.join(os.path.dirname(BASE), "글꼴")   # 사용자가 추가한 글꼴 파일 (데이터 — git·배포판 제외)
_FONT_TYPES = {"woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf", "otf": "font/otf"}


def user_fonts():
    """글꼴 폴더의 글꼴 파일 → [{name: 글꼴 이름(파일 이름에서), file}]"""
    try:
        return [{"name": os.path.splitext(f)[0], "file": f} for f in sorted(os.listdir(FONT_DIR)) if f.rsplit(".", 1)[-1].lower() in _FONT_TYPES]
    except OSError:
        return []


def load_json(path, default):
    for i in range(4):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:   # 다른 요청이 막 바꿔치기하는 순간 (Windows) — 잠깐 뒤 다시
            time.sleep(0.03 * (i + 1))
        except (OSError, ValueError):
            return default
    return default


_SAVE_LOCK = threading.Lock()


def save_json(path, data):
    """임시 파일에 쓴 뒤 바꿔치기. 한 번에 하나씩, 임시 파일 이름은 호출마다 다르게 —
    예전엔 모두 같은 '.tmp' 에 써서, 저장 요청이 겹치면(원고 화면의 연속 저장) 두 글이 섞여 JSON 이 깨졌다(2026-09-30)."""
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with _SAVE_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            for i in range(6):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:   # 누가 읽는 중이거나 백신·색인기가 잠깐 잡고 있을 때
                    if i == 5:
                        raise
                    time.sleep(0.04 * (i + 1))
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def archive_pdfs():
    try:
        return sorted(f for f in os.listdir(ARCHIVE)
                      if f.lower().endswith(".pdf")
                      and os.path.isfile(os.path.join(ARCHIVE, f)))
    except OSError:
        return []


def parse_name(filename):
    stem = os.path.splitext(filename)[0]
    parts = stem.split("_", 3)
    if len(parts) == 4 and parts[0].isdigit():
        return {"year": parts[0], "journal": parts[1], "author": parts[2], "title": parts[3]}
    return {"year": "", "journal": "", "author": "", "title": stem}


def refresh_new_papers():
    """보관소에 새로 들어온 논문에 제안 라벨을 붙이고 본문 인덱스도 채운다."""
    global _texts_cache
    if _refreshing.is_set():
        return
    _refreshing.set()
    try:
        _refresh_new_papers()
    finally:
        _refreshing.clear()


def _refresh_new_papers():
    global _texts_cache
    with _lock:
        tags = load_json(TAGS_PATH, {})
    new_files = [f for f in archive_pdfs() if f not in tags]
    texts = load_json(TEXTS_PATH, {})
    missing = [f for f in archive_pdfs() if f not in texts]
    if missing:
        try:
            from pypdf import PdfReader
            for f in missing:
                try:
                    reader = PdfReader(os.path.join(ARCHIVE, f))
                    if reader.is_encrypted:
                        reader.decrypt("")
                    t = " ".join((p.extract_text() or "") for p in reader.pages)
                    texts[f] = " ".join(t.lower().split())
                except Exception:
                    texts[f] = ""
            with _lock:
                save_json(TEXTS_PATH, texts)
        except ImportError:
            pass
    if new_files:
        new_titles = {}
        for f in new_files:
            try:
                meta = intake.resolve_meta(os.path.join(ARCHIVE, f))   # 수집 모듈의 DOI→Crossref 조회를 같이 쓴다
                if meta and meta.get("title"):
                    new_titles[f] = meta["title"]
            except Exception:
                pass
        groups = load_json(LABELS_PATH, {})
        initial = catalog_is_initial(groups)   # 체계가 아직 없으면 분류할 라벨도 없다 → Claude 를 부르지 않고 제목만 적어 둠 (체계를 만든 뒤 '전체 논문 다시 분류')
        for f in new_files:
            title = new_titles.get(f) or parse_name(f)["title"]
            text = texts.get(f, "")
            # 1순위: Claude가 실제 주제를 판정 / 실패 시 규칙 기반으로 폴백
            groups = load_json(LABELS_PATH, {})   # 앞 논문 분류가 새 라벨을 추가했을 수 있음
            if initial:
                entry = {"labels": [], "suggested": [], "rejected": []}
                if f in new_titles:
                    entry["title"] = new_titles[f]
                with _lock:
                    tags = load_json(TAGS_PATH, {})
                    if f not in tags:
                        tags[f] = entry
                        save_json(TAGS_PATH, tags)
                continue
            picked = classify_with_claude(title, rules.keyword_section(text), text[:6000], groups)
            if picked is not None:
                entry = {"labels": picked, "suggested": [], "rejected": []}
            else:  # Claude 실패(한도·시간초과 등): 규칙으로 임시 분류하고, 다음 /api/data 때 재시도하도록 표시
                auto, sugg = rules.classify_labels(title, text)
                entry = {"labels": auto, "suggested": sugg, "rejected": [], "claude_tries": 1}
            if f in new_titles:
                entry["title"] = new_titles[f]
            with _lock:
                tags = load_json(TAGS_PATH, {})
                if f not in tags:
                    tags[f] = entry
                    save_json(TAGS_PATH, tags)
    # Claude 분류가 실패했던 논문 재시도 (한 번에 3편, 논문당 최대 3회). 사용자가 손댄 항목(rejected 있음)은 건드리지 않음
    with _lock:
        tags = load_json(TAGS_PATH, {})
    have = set(archive_pdfs())
    retry = [f for f, e in tags.items() if 0 < e.get("claude_tries", 0) < 3 and not e.get("rejected") and f in have][:3]
    if retry and catalog_is_initial(load_json(LABELS_PATH, {})):
        retry = []
    if retry:
        groups = load_json(LABELS_PATH, {})
        for f in retry:
            e = tags[f]
            title = e.get("title") or parse_name(f)["title"]
            text = texts.get(f, "")
            picked = classify_with_claude(title, rules.keyword_section(text), text[:6000], groups)
            with _lock:
                tags = load_json(TAGS_PATH, {})
                cur = tags.get(f)
                if not cur:
                    continue
                if picked is not None:
                    merged = list(dict.fromkeys(cur.get("labels", []) + picked))
                    cur["labels"] = merged
                    cur["suggested"] = [s for s in cur.get("suggested", []) if s not in merged]
                    cur.pop("claude_tries", None)
                else:
                    cur["claude_tries"] = cur.get("claude_tries", 0) + 1
                save_json(TAGS_PATH, tags)
    with _lock:
        _texts_cache = texts


# ---------- 논문 수집 (다운로드 폴더 감시 → Crossref → 이름 바꿔 보관) ----------
# 예전의 별도 프로그램(paper-organizer)을 intake.py 로 합쳤다. 서버 안 스레드로 돌고, 홈 화면 '수집' 패널이 상태·설정을 다룬다.
intake.init(load_json=load_json, save_json=save_json, archive=ARCHIVE)
intake.start()


# ---------- 원고(작성) 모듈 ----------
sys.path.insert(0, BASE)
import manuscript as ms
ms.init(BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, TAGS_PATH=TAGS_PATH, load_json=load_json, save_json=save_json,
        claude=_claude, claude_json=ask_claude_json, no_window=_no_window, openalex_search=openalex_search,
        claude_text=claude_text, claude_run=claude_run, extract_abstract=extract_abstract_from_pdf, elsevier_key=_elsevier_key,   # 원고 '본보기'(잘 쓴 논문의 구조)용
        paper_body=lambda name: pdf_body_and_asides(name)[0], claude_error=claude_error, claude_cwd=claude_cwd(), claude_env=claude_env, engine=engine)   # engine: 도식의 Claude 호출이 엔진을 가르게

# ---------- 단어장 (담기는 여기, 외우기는 Anki) ----------
import vocab
vocab.init(BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, TAGS_PATH=TAGS_PATH, load_json=load_json, save_json=save_json,
           claude=_claude, claude_json=ask_claude_json)

# ---------- 공부 (내 서재의 논문만으로 쓰는 교과서 한 장 — 문장마다 논문의 원문 문장에 묶는다) ----------
import study

_EQ_BUILDING, _EQ_LOCK = {}, threading.Lock()   # 읽기 창이 띄운 수식 색인 만들기 (논문 이름 → 시작 시각)


def _eq_build_job(name):
    try:
        study._ei().build(name, title=os.path.splitext(name)[0][:120], model="sonnet")
    except Exception as e:
        logging.warning("수식 색인 실패 %s: %s", name, e)
    finally:
        with _EQ_LOCK:
            _EQ_BUILDING.pop(name, None)
_EQ_BACKFILL = {"todo": 0, "done": 0, "fail": 0, "t": 0, "on": False}      # 밀린 수식 전사의 진행 (/api/eqindex 의 backlog)


def eq_needs(name):
    """번역에 수식 그림([[EQ]])이 있는데 이 판(INDEX_V)의 쓸 만한 색인이 없는가 — 실패한 색인은 10분 안에는 다시 시도하지 않는다(eqindex.build 와 같은 규칙)"""
    try:
        name = os.path.basename(str(name or ""))
        p = gen_path(name, "translation")
        if not name or not os.path.isfile(p) or not os.path.isfile(os.path.join(ARCHIVE, name)):
            return False
        ei = study._ei()
        d = ei.load(name)
        if d and d.get("v") == ei.INDEX_V and (d.get("ok") or time.time() - (d.get("t") or 0) < ei._RETRY_AFTER):
            return False
        with open(p, encoding="utf-8") as fh:
            return "[[EQ:" in fh.read()
    except Exception:
        return False


def _eq_drop(name):
    """번역이 다시 만들어진 논문의 옛 수식 색인을 지운다 — 색인은 번역의 [[EQ]] 그림 이름·문장 번호에 묶여 있어 새 번역과 맞지 않는다 (2026-11-08)"""
    try:
        p = study._ei().index_path(os.path.basename(str(name or "")))
        if os.path.isfile(p):
            os.remove(p)
    except Exception as e:
        logging.warning("옛 수식 색인 지우기 실패 %s: %s", name, e)


def eq_build_start(name):
    """수식 색인 만들기를 배경에서 시작한다(이미 돌고 있으면 그대로) → 돌고 있으면 True.
    사용자(2026-11-07): '전사는 그냥 무조건 하는 걸로 — 토큰 그 정도는 남는 장사' — 번역을 열 때(GET /api/eqindex)·번역이 끝날 때·밀린 것(eq_backfill)이 모두 이 길로"""
    name = os.path.basename(str(name or ""))
    if not name or not engine_exe():
        return False
    with _EQ_LOCK:
        if name in _EQ_BUILDING:
            return True
        _EQ_BUILDING[name] = time.time()
    threading.Thread(target=_eq_build_job, args=(name,), name="eqindex-build", daemon=True).start()
    return True


def eq_backfill():
    """번역에 수식 그림이 있는데 색인이 없거나 옛 판인 논문을 배경에서 차례로 전사한다 — 서버를 켠 뒤 90초부터, 2편씩, 최근 번역부터.
    Claude 호출에 문제(로그인·한도)가 있으면 10분씩 쉰다. 사용자가 그 사이 연 논문은 eq_build_start 가 먼저 돈다(_EQ_BUILDING 으로 겹치지 않는다)."""
    time.sleep(90)
    try:
        todo = [f for f in os.listdir(ARCHIVE) if f.lower().endswith(".pdf") and eq_needs(f)]
        todo.sort(key=lambda f: -os.path.getmtime(gen_path(f, "translation")))
    except Exception as e:
        logging.warning("수식 전사 밀린 것 세기 실패: %s", e)
        return
    _EQ_BACKFILL.update(todo=len(todo), done=0, fail=0, t=time.time(), on=bool(todo))
    logging.info("수식 전사 밀린 것 %d편 — 배경에서 2편씩", len(todo))
    sem = threading.BoundedSemaphore(2)

    def one(f):
        try:
            while claude_error():          # 로그인 만료·한도 — 풀릴 때까지 10분씩
                time.sleep(600)
            if not eq_needs(f):
                return
            with _EQ_LOCK:
                mine = f not in _EQ_BUILDING
                if mine:
                    _EQ_BUILDING[f] = time.time()
            if mine:
                _eq_build_job(f)
            while f in _EQ_BUILDING:       # 사용자가 열어 먼저 돌고 있으면 끝나길 기다린다
                time.sleep(5)
            d = study._ei().load(f)
            _EQ_BACKFILL["done" if d and d.get("ok") else "fail"] += 1
        except Exception as e:
            _EQ_BACKFILL["fail"] += 1
            logging.warning("수식 전사 실패 %s: %s", f, e)
        finally:
            sem.release()

    for f in todo:
        if not engine_exe():
            break
        sem.acquire()
        threading.Thread(target=one, args=(f,), name="eqindex-backfill", daemon=True).start()
    for _ in range(2):
        sem.acquire()
    _EQ_BACKFILL["on"] = False
    logging.info("수식 전사 밀린 것 끝 — 됨 %d · 실패 %d", _EQ_BACKFILL["done"], _EQ_BACKFILL["fail"])


def gen_ensure(name, kind):
    """공부가 읽기 전에 번역·요약을 만들어 달라고 할 때(2026-10-19) — 있으면 done, 돌고 있으면 running, 아니면 시작해서 started. /api/generate 와 같은 길."""
    name = os.path.basename(str(name or ""))
    if kind not in ("summary", "translation") or not os.path.isfile(os.path.join(ARCHIVE, name)):
        return "none"
    if os.path.isfile(gen_path(name, kind)):
        return "done"
    key = (name, kind)
    job = _jobs.get(key)
    if job and job.get("status") == "running":
        return "running"
    _jobs[key] = {"status": "running"}
    threading.Thread(target=run_generation, args=(name, kind, None), daemon=True).start()
    return "started"


def gen_state(name, kind):
    """done · running · none(작업이 없고 파일도 없음) · 'error:까닭'"""
    name = os.path.basename(str(name or ""))
    if os.path.isfile(gen_path(name, kind)):
        return "done"
    job = _jobs.get((name, kind))
    if job is None:
        return "none"
    if job.get("status") == "error":
        return "error:" + str(job.get("error") or "")[:160]
    return "running"


def gen_start(name, kind, force=False, by=""):
    """자동 번역(autotr)이 쓰는 시작 길 — /api/generate 와 같되 있는 파일을 지우지 않는다: force 면 있어도 다시 만들어 끝에서 덮어쓴다(실패하면 옛 파일이 그대로 남는다).
    → started · running(이미 돌고 있음) · done(있고 force 아님) · none(그런 논문이 없음)"""
    name = os.path.basename(str(name or ""))
    if kind not in ("summary", "translation") or not os.path.isfile(os.path.join(ARCHIVE, name)):
        return "none"
    key = (name, kind)
    job = _jobs.get(key)
    if job and job.get("status") == "running":
        return "running"
    if not force and os.path.isfile(gen_path(name, kind)):
        return "done"
    _jobs[key] = {"status": "running", "auto": bool(by), "by": by}
    threading.Thread(target=run_generation, args=(name, kind, None), daemon=True).start()
    return "started"


def job_state(name, kind):
    """작업 하나의 상태(job_view) — 없으면 {status: none}. 파일이 있어도 작업이 돌고 있으면 running (gen_state 는 파일이 있으면 done 이라 다시 만드는 중을 못 가른다)"""
    j = _jobs.get((os.path.basename(str(name or "")), kind))
    return job_view(j) if j else {"status": "none"}


def job_clear(name, kind):
    """끝난(실패한) 작업 기록을 지운다 — 자동 번역이 실패를 제 기록에 옮긴 뒤 홈이 '실패' 로 보이지 않게"""
    key = (os.path.basename(str(name or "")), kind)
    j = _jobs.get(key)
    if j and j.get("status") != "running":
        _jobs.pop(key, None)


def jobs_running(auto=None):
    """도는 요약·번역 작업 수 — auto=True 는 자동 번역이 띄운 것만, False 는 사람이 시킨 것만"""
    return sum(1 for k, j in list(_jobs.items()) if j.get("status") == "running" and k[1] in ("summary", "translation") and (auto is None or bool(j.get("auto")) == auto))


study.init(BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, load_json=load_json, save_json=save_json, claude_run=claude_run, claude_error=claude_error, claude_cancel=claude_cancel, pref_abbrs=pref_file_abbrs,
           gen_ensure=gen_ensure, gen_state=gen_state)

# ---------- 논문의 그림·표 — 휴대폰 화면이 번역 사이에 끼운다 (2026-11-07, 사용자: '폰으로 논문 볼 때 그림 보는 게 불편해 — 적재적소에, 스크롤 내리며 보고, 확대도, 캡션도') ----------
# 캡션 자리(figcrop.captions)에서 그림·표를 잘라 번역\그림\<stem>\fig<n>.png · tab<n>.png 에 둔다 — 그림은 공부의 그림 색인이 쓰는 것과 같은 파일(이미 잘라 둔 199편은 그대로 쓴다).
# 목록은 번역\그림\<stem>\_목록.json 에 두고 PDF 의 mtime 으로 무효화한다. 처음 여는 논문은 캡션 목록을 바로 주고 자르기는 배경 스레드에서(building) — 화면이 2초마다 다시 묻는다.
# 캡션 번역은 .캡션.json 이 있을 때만 붙인다(Claude 를 부르지 않는다 — 토큰 0). 그림을 가리키는 문장 번호(refs)는 정렬표에서 'Fig. n'·'Table n' 을 말한 문장(번호 순 4개까지) — 화면이 그 첫 문장의 문단 아래에 그림을 둔다.
import figcrop

FIGS_V = 3      # 2: figcrop 의 그림 영역 규칙을 고친 뒤(2026-11-07) 목록을 다시 — 잘라 둔 PNG 는 그대로, 못 잘랐던 것만 다시 시도한다 · 3: 서재의 PNG 를 고친 규칙(다른 캡션은 경계)으로 다시 자르고 글만 잘라 온 것은 지운 뒤(2026-11-09)
_FIG_BUILDING, _FIG_LOCK = {}, threading.Lock()      # 논문 이름 → {"t", "items"} (자르는 중)
_FIG_REF_RX = re.compile(r"(?i)\b(fig(?:ure|s)?\.?|tables?)\s*(\d{1,3}(?:\s*(?:,|and|&|to|\u2013|\u2014|-)\s*\d{1,3})*)(?!\d|\.\d)")   # 'Fig. 3', 'Figs. 3 and 4', 'Table 2', 'Figs. 3\u20135' — 뒤에 숫자·'.숫자'(3.2절) 만 막는다, 문장 끝 마침표는 둔다
_FIG_RANGE_RX = re.compile(r"(\d+)\s*(?:to|\u2013|\u2014|-)\s*(\d+)")


def fig_dir(name):
    return os.path.join(GEN_DIR, "그림", os.path.splitext(os.path.basename(name))[0])


def _fig_list_path(name):
    return os.path.join(fig_dir(name), "_목록.json")


def _fig_img_name(kind, n):
    return ("fig%d.png" if kind == "fig" else "tab%d.png") % n


def _png_size(path):
    """PNG 의 가로·세로(IHDR) — 화면이 그림이 오기 전에 자리를 잡아 두게"""
    try:
        with open(path, "rb") as f:
            b = f.read(24)
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
    except Exception:
        pass
    return None


def _fig_mentions(name):
    """정렬표에서 'Fig. n'·'Table n' 을 말한 문장 → {(kind, n): [문장 번호(숫자 글), ...]} (번호 순 4개까지). 본문 문장이 곁텍스트(캡션)보다 앞 번호라 첫 것이 본문의 첫 언급이다"""
    al = load_json(align_path(name), {}) or {}
    hits = {}
    for k, v in al.items():
        t = (v.get("t") if isinstance(v, dict) else "") or ""
        if len(t) < 25:
            continue
        digits = re.sub(r"\D", "", str(k))
        if not digits:
            continue
        num = int(digits)
        for m in _FIG_REF_RX.finditer(t):
            kind = "table" if m.group(1).lower().startswith("t") else "fig"
            ns = set(int(x) for x in re.findall(r"\d+", m.group(2)))
            for a, b in _FIG_RANGE_RX.findall(m.group(2)):      # 'Figs. 3\u20135' 는 3·4·5
                a, b = int(a), int(b)
                if 0 < b - a <= 6:
                    ns.update(range(a, b + 1))
            for n in ns:
                hits.setdefault((kind, n), set()).add((num, digits))
    return {key: [d for _, d in sorted(v)[:4]] for key, v in hits.items()}


def _fig_quick(name, pdf):
    """캡션 목록 → [{kind, n, page, en, img}] — img 는 PNG 가 이미 있을 때만(없으면 None → 배경에서 자른다)"""
    d = fig_dir(name)
    out = []
    for c in figcrop.captions(pdf):
        img = _fig_img_name(c["kind"], c["n"])
        out.append({"kind": c["kind"], "n": c["n"], "page": c["page"], "en": (c.get("text") or "")[:600], "img": img if os.path.isfile(os.path.join(d, img)) else None})
    return out


def _fig_build_job(name, pdf, items):
    """없는 그림·표를 차례로 잘라 두고 목록을 저장한다 (한 편에 그림마다 0.2~0.5초). 못 자른 것은 err 로 적어 PDF 가 그대로인 동안 다시 시도하지 않는다"""
    try:
        d = fig_dir(name)
        os.makedirs(d, exist_ok=True)
        for it in items:
            if it.get("img"):
                continue
            img = _fig_img_name(it["kind"], it["n"])
            png = os.path.join(d, img)
            try:
                r = figcrop.crop(pdf, it["kind"], it["n"], png)
            except Exception as e:
                r = {"err": str(e)[:100]}
            if "err" in r or not os.path.isfile(png):
                it["err"] = str(r.get("err") or "?")[:100]
            else:
                it["img"] = img
        save_json(_fig_list_path(name), {"v": FIGS_V, "mtime": os.path.getmtime(pdf), "figs": [dict(it) for it in items]})
    except Exception as e:
        logging.warning("그림 자르기 실패 %s: %s", name, e)
    finally:
        with _FIG_LOCK:
            _FIG_BUILDING.pop(name, None)


def paper_figs(name):
    """논문의 그림·표 → {figs: [{kind, n, page, en, ko, what, img, w, h, refs, err}], building, ko}.
    ko = 캡션 번역(.캡션.json 이 있을 때), what = 그림 색인의 '그림 읽기'(있을 때), img 가 None 이면 아직 자르는 중(building)이거나 못 자른 것(err)"""
    name = os.path.basename(str(name or ""))
    pdf = os.path.join(ARCHIVE, name)
    if not name or not os.path.isfile(pdf):
        return {"figs": [], "building": False, "error": "no file"}
    mt = os.path.getmtime(pdf)
    building = False
    d = load_json(_fig_list_path(name), None)
    if isinstance(d, dict) and d.get("v") == FIGS_V and abs((d.get("mtime") or 0) - mt) < 2 and isinstance(d.get("figs"), list):
        items = d["figs"]
    else:
        with _FIG_LOCK:
            b = _FIG_BUILDING.get(name)
        if b is None:
            try:
                items = _fig_quick(name, pdf)
            except Exception as e:
                return {"figs": [], "building": False, "error": str(e)[:200]}
            if any(not it.get("img") for it in items):
                with _FIG_LOCK:
                    b = _FIG_BUILDING.get(name)
                    if b is None:
                        _FIG_BUILDING[name] = {"t": time.time(), "items": items}
                        threading.Thread(target=_fig_build_job, args=(name, pdf, items), daemon=True).start()
                    else:
                        items = b["items"]
                building = True
            else:
                try:
                    os.makedirs(fig_dir(name), exist_ok=True)
                    save_json(_fig_list_path(name), {"v": FIGS_V, "mtime": mt, "figs": items})
                except Exception as e:
                    logging.warning("그림 목록 저장 실패 %s: %s", name, e)
        else:
            items, building = b["items"], True
    items = [dict(it) for it in items]      # 자르는 스레드가 고치는 중일 수 있다
    ko = {}
    caps = load_json(captions_path(name), None)
    if isinstance(caps, dict):
        for c in caps.get("captions") or []:
            if isinstance(c, dict) and c.get("ko"):
                ko[(c.get("kind"), c.get("n"))] = str(c["ko"])[:600]
    what, idx_mt = {}, 0
    try:
        fi = study._fi()
        idx_mt = os.path.getmtime(fi.index_path(name)) if os.path.isfile(fi.index_path(name)) else 0      # 색인이 본 PNG 보다 새로 자른 PNG 에는 옛 poor 판정을 쓰지 않는다
        for x in (fi.load(name) or {}).get("figs") or []:
            if isinstance(x, dict) and x.get("what"):
                what[x.get("n")] = {"what": str(x["what"])[:500], "type": x.get("type"), "q": x.get("quality")}
    except Exception:
        pass
    try:
        refs = _fig_mentions(name)
    except Exception:
        refs = {}
    dd = fig_dir(name)
    out = []
    for it in items:
        key = (it.get("kind"), it.get("n"))
        o = {"kind": it.get("kind"), "n": it.get("n"), "page": it.get("page"), "en": it.get("en") or "", "ko": ko.get(key, ""), "img": it.get("img"), "refs": refs.get(key, [])}
        if o["img"]:
            sz = _png_size(os.path.join(dd, o["img"]))
            if sz:
                o["w"], o["h"] = sz
        if it.get("kind") == "fig" and what.get(it.get("n")) and o["img"]:
            try:
                seen = os.path.getmtime(os.path.join(dd, o["img"])) <= idx_mt + 1      # 색인이 본 바로 그 PNG 인가 — 그 뒤 다시 자른 그림에는 옛 '그림 읽기'·poor 판정을 붙이지 않는다 (2026-11-09)
            except OSError:
                seen = False
            if seen:
                o["what"] = what[it["n"]]["what"]
                o["type"] = what[it["n"]].get("type")
                if what[it["n"]].get("q") == "poor":
                    o["poor"] = True      # 그림 색인이 '잘렸거나 흐리다' 고 본 그림 — 화면이 싣지 않는다
        if it.get("err"):
            o["err"] = it["err"]
        out.append(o)
    return {"figs": out, "building": building, "ko": bool(ko)}


# ---------- 연구 노트 (연구 주제를 놓고 Claude 와 토의 — 서재 전체·공부 장·탐색 기록·인용 이웃·원고를 알고 답한다. 사용자 2026-10-08) ----------
import notes
notes.init(sweep=True, BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, TAGS_PATH=TAGS_PATH, load_json=load_json, save_json=save_json, claude_run=claude_run, claude_error=claude_error, claude_cancel=claude_cancel,
           paper_line=ms._paper_line, ms_list=ms.list_ms, ms_load=ms.load_ms, ms_new=ms.new_ms, ms_save=ms.save_ms, study_list=study.list_studies, study_load=study._load, HIST_DIR=HIST_DIR, libnet_gaps=libnet_gaps, pref_abbrs=pref_file_abbrs, pdf_blocks=pdf_blocks, fix_mu=fix_mu_glyphs)

# ---------- 서재 문장 색인 (2026-11-09, 사용자: '데이터베이스 색인을 잘해놓으면 되는 거 아닌가. 주제 맞는 거만 찾음 되잖아') ----------
# 서재 전체의 문장(공부가 쓰는 study._paper_sents)을 영어 토큰·한국어 두 글자 묶음으로 뒤집어 두고, 연구 노트가 물음마다 낱말이 맞는 문장 50개쯤을 물음에 붙인다(모델 호출 없음).
# 켠 뒤 25초에 배경에서 만든다(338편·문장 10만 개에 30초쯤, 40 MB 안팎). 서재가 바뀌면 60초 안에 다시. 상태는 GET /api/libindex.
import libindex
libindex.init(GEN_DIR=GEN_DIR, ARCHIVE=ARCHIVE, paper_sents=study._paper_sents, readable=study._readable, is_korean=study._is_korean_doc, archive_pdfs=archive_pdfs, paper_line=ms._paper_line, pref_abbrs=pref_file_abbrs)
notes.cfg.update(libindex=libindex)

# ---------- 서재 학습 (2026-10-25, 사용자: '서재의 논문을 다 학습하고, 서론은 왜 이런 구조고 이 문장은 왜 이런 문장인지 전부') ----------
# 논문마다 네 층 주석(논문·절·문단·문장 + 약속-이행 사슬)을 번역\주석\ 에, 저널 묶음·절마다 '이렇게 쓴다' 바탕을 번역\주석\_바탕\ 에. 원고·연구 노트·공부의 쓰기가 corpus.knowledge_text·exemplars_text 로 꺼내 쓴다.
# 설정(설정.json 의 learn)대로 밤 시간대에 하루 상한만큼 배경으로 돈다 — 화면은 /learn.
import corpus
import mapper as _mapper
corpus.init(BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, load_json=load_json, save_json=save_json, claude_run=claude_run, settings=_mapper.settings, save_settings=_mapper.save_settings, pref_abbrs=pref_file_abbrs)
ms.cfg.update(knowledge=corpus.knowledge_text, exemplars=corpus.exemplars_text, note_load=notes._load, kstats=corpus.stats_for, kband=corpus.band_for, pref_abbrs=pref_file_abbrs, field_text=notes.field_text)   # 쓰기 지시문에 바탕·같은 자리의 실제 문단, 논증 모형에 연결된 연구 노트
notes.cfg.update(knowledge=corpus.knowledge_text, exemplars=corpus.exemplars_text, kband=corpus.band_for, designs=corpus.similar_designs, designs_text=corpus.designs_text,
                 plan_search=plan_search, build_boolean=build_boolean, openalex_boolean=openalex_boolean, owned_map=owned_map, forest_material=corpus.forest_material,   # 큰 물음의 재료 (2026-10-28)   # 서론 구조의 분포 점검 · 유사 연구의 설계 · 공백 검증(탐색 기계)(2026-10-26)
                 world_search=world_search, world_terms=world_terms, paper_card=corpus.paper_card, forest_examples=corpus.forest_examples, claude_usage=claude_usage, problems_text=corpus.problems_text,
                 frame_text=corpus.frame_text, frame_build=corpus.frame_build, summary_body=corpus.summary_body, libnet_load=libnet_load)   # 틀 카드 · 틀 벗어나기의 재료(서재 인용 색인) (2026-11-27)   # 구독 사용량 · 열린 문제 장부 (2026-11-26)   # 대화 안의 선행연구: 세상의 문헌 · 서재 논문 카드 · 숲 논문의 보기 (2026-11-11)


# ---------- 분야 지도 (2026-11-26, 사용자: '세계 대가들이랑 이야기하는 정도의 수준을 원하는데 … 그사람은 산업도 잘 알고 연구도 잘 알고 다른분야도 알고') ----------
# 우선 저널의 최근 논문 전부(제목·초록·교신저자·기관 — OpenAlex, 초록은 Scopus 로 채움)를 주제로 나눠 '지금 묻는 것 · 옮겨 간 곳 · 되풀이되는 과제 · 이끄는 곳' 을 정리해 둔다(관련맵\분야지도\).
# 연구 노트의 배경에 들어간다. 저절로 만들지 않는다 — /learn 의 「분야 지도」 나 POST /api/fieldmap {op: build}.
import fieldmap


def _fieldmap_journals():
    """[(파일 약어, 이름, OpenAlex source id)] — 우선 저널(⚙ 설정 → 연결)"""
    try:
        pref_source_ids()      # 캐시(저널ID.json)를 채운다
    except Exception:
        pass
    cache = load_json(_PREF_ID_PATH, {}) or {}
    try:
        m = {intake.normalize_journal(k): str(v) for k, v in (load_json(os.path.join(BASE, "수집설정.json"), {}).get("저널약어") or {}).items()}
    except Exception:
        m = {}
    out = []
    for name in preferred_journals():
        hit = cache.get(_jnorm(name)) or {}
        if not hit.get("id"):
            continue
        try:
            ab = (m.get(intake.normalize_journal(name)) or intake.auto_abbrev(name)).upper()
        except Exception:
            ab = re.sub(r"[^A-Z]", "", name.title())[:6] or "J"
        out.append((ab, name, hit["id"]))
    return out


def _fieldmap_lib_titles():
    """서재 논문의 제목(파일 이름의 제목 부분 — 80자에서 잘려 있다) — 지도의 주제마다 '서재에 몇 편' 을 세는 데 쓴다"""
    out = []
    for f in archive_pdfs():
        m = re.match(r"^\d{4}_[^_]+_[^_]+_(.+)\.pdf$", f, re.I)
        if m:
            out.append(m.group(1))
    return out


fieldmap.init(MAPS_DIR=MAPS_DIR, load_json=load_json, save_json=save_json, claude_run=claude_run, journals=_fieldmap_journals, elsevier_key=_elsevier_key, lib_titles=_fieldmap_lib_titles)
notes.cfg.update(fieldmap_text=fieldmap.text)


# ---------- Claude 채팅이 보는 폴더 (2026-11-07, 사용자: '데이터베이스를 폴더째 공유해서 클로드 chat 에서도 쓸 수 있게 … 라이브러리식으로 필요한 정보만 쏙쏙') ----------
# 연구 노트·공부·논문 요약·번역·원고를 Claude 채팅이 읽기 좋은 md 사본으로 한 폴더에 만들어 둔다(차례 → 필요한 파일). 한쪽 방향이고 토큰은 들지 않는다.
# 그 폴더의 「Athenaeum에 남기기」 에 Claude 채팅이 쓴 글은 그 연구 노트의 대화에 'Claude 채팅에서 가져온 글' 로 붙는다. 켜고 끄기는 ⚙ 설정 → AI.
import shelf
shelf.init(BASE=BASE, ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, TAGS_PATH=TAGS_PATH, LABELS_PATH=LABELS_PATH, HIST_DIR=HIST_DIR, load_json=load_json, save_json=save_json,
           settings=_mapper.settings, save_settings=_mapper.save_settings, archive_pdfs=lambda: archive_pdfs(), parse_name=lambda f: parse_name(f), gen_path=gen_path,
           notes_path=notes_path, load_notes=load_notes, is_review=is_review_paper, pref_abbrs=pref_file_abbrs, paper_line=ms._paper_line, load_readlog=load_readlog)


# ---------- 자동 번역 (2026-11-08, 사용자: '내가 안 보는 동안에도 새로 논문 있으면 알아서 전문 번역 만들고, 너무 옛 번역 있으면 알아서 다시 생성하게 해 줘') ----------
# 새로 들어온 논문은 한 번에 한 편씩 바로(하루 상한), 옛 판(설정의 날짜 이전에 만든 번역)은 밤 시간대에 하룻밤 n편씩 — ★ 읽을 논문·최근에 읽은 것부터. 설정은 ⚙ 설정 → AI 「번역 자동으로」.
# 다시 만들면 문장 번호가 바뀌므로: 옛 파일은 번역\_옛판\ 에, 옛→새 번호 대응표는 .번역.옛번호.json 에, 학습 주석은 지워 다음 밤에 다시, 바탕의 본보기 번호는 옮기고, 수식 색인은 새 번역으로 다시 만든다.
def on_retranslated(name, sidmap):
    """번역이 다시 만들어진 뒤 — 문장 번호에 묶인 것들을 맞춘다 (autotr 이 끝낼 때 부른다)"""
    stem = os.path.splitext(os.path.basename(str(name or "")))[0]
    try:
        corpus.on_retranslated(stem, sidmap)    # 주석은 지워 pending 으로(다음 학습에), 바탕의 본보기·표식은 새 번호로
    except Exception as e:
        logging.warning("주석 되맞춤 실패 %s: %s", name, e)
    try:
        study._SENT_CACHE.pop(name, None)
    except Exception:
        pass
    try:
        ms._ABS_CACHE.clear()
    except Exception:
        pass
    if eq_needs(name):                          # run_generation 이 옛 색인을 지우고 새로 띄웠다 — 그 사이 못 띄웠으면 여기서
        eq_build_start(name)


import paperrefs   # 논문의 참고문헌 목록 — 읽기 창·휴대폰에서 인용 번호를 누르면 DOI·서재의 논문 (2026-11-24)
paperrefs.init(ARCHIVE=ARCHIVE, MAP_DIR=MAPS_DIR, load_json=load_json, save_json=save_json, ref_file=ms._ref_file, paper_meta=ms.paper_meta)

import autotr
autotr.init(ARCHIVE=ARCHIVE, GEN_DIR=GEN_DIR, load_json=load_json, save_json=save_json, settings=_mapper.settings, save_settings=_mapper.save_settings,
            gen_path=gen_path, align_path=align_path, info_path=tr_info_path, oldnum_path=oldnum_path, gen_start=gen_start, job_state=job_state, job_clear=job_clear, jobs_running=jobs_running,
            claude_error=claude_error, engine_ok=lambda: bool(engine_exe()), load_stars=load_stars, load_readlog=load_readlog, archive_pdfs=archive_pdfs,
            paper_sents=study._paper_sents, is_korean=study._is_korean_doc, on_retranslated=on_retranslated,
            labeled=lambda f: bool(((load_json(TAGS_PATH, {}) or {}).get(f) or {}).get("labels") or ((load_json(TAGS_PATH, {}) or {}).get(f) or {}).get("suggested")),   # 새 논문의 요약은 라벨이 붙은 뒤에(리뷰/연구 요약이 라벨로 갈린다 — 길어도 150초만 기다린다)
            others_busy=lambda: bool(corpus._STATE.get("batch_on")) or bool(study._JOBS))   # 밤의 옛 판 다시 만들기는 학습 배치·공부가 도는 동안 기다린다 (Opus 호출이 겹쳐 한도에 걸리지 않게)


def settings_view():
    """⚙ 환경설정에 보이는 서버 쪽 설정 — 키 값은 끝 4자만, 우선 저널, 전용 Claude 계정(폴더·로그인 여부)"""
    import mapper
    s = mapper.settings()
    k = mapper.api_key()
    ek = (s.get("elsevier_api_key") or "").strip()
    cd = claude_config_dir()
    return {"openalex_api_key_set": bool(k), "openalex_api_key_tail": k[-4:] if k else "",
            "elsevier_api_key_set": bool(ek), "elsevier_api_key_tail": ek[-4:] if ek else "",
            "preferred_journals": preferred_journals(), "preferred_journals_default": _PREF_DEFAULT,
            "preferred_journals_custom": isinstance(s.get("preferred_journals"), list),
            "claude_own_account": bool(cd), "claude_config_dir": cd, "claude_logged_in": claude_logged_in(cd),
            "engine": engine(), "engines": ENGINES, "claude_found": bool(find_claude()),
            "codex_found": bool(find_codex()), "codex_path": find_codex() or "", "codex_version": codex_version(), "codex_logged_in": codex_logged_in(),
            "codex_own_account": bool(codex_home()), "codex_home": codex_home(), "codex_model": codex_models()[0], "codex_model_fast": codex_models()[1],
            "codex_defaults": [CODEX_DEFAULT_MODEL, CODEX_DEFAULT_FAST], "codex_install_cmd": CODEX_INSTALL_CMD}


def start_view():
    """「처음 설정」(/start) 화면의 재료 — Claude Code 설치·로그인, 수집 폴더, 라벨 체계, 우선 저널, 학습, 서재 편수.
    보여 주기만 한다: 값을 바꾸는 길은 전부 있던 API(/api/settings · /api/intake · /api/learn · /labels · ⚙ 환경설정)다. 2026-11-01"""
    import corpus
    pdfs = archive_pdfs()
    groups = load_json(LABELS_PATH, {})
    meta = label_meta(groups)
    nlab = sum(len(v) for g, v in label_groups(groups).items() if g not in meta["고정"])
    sv = settings_view()
    exe = find_claude()
    try:
        iv = intake.view()
    except Exception:
        iv = {}
    try:
        learn_on = bool(corpus.settings().get("on"))
    except Exception:
        learn_on = False
    return {"version": app_version(), "papers": len(pdfs),
            "translations": sum(1 for f in pdfs if os.path.exists(gen_path(f, "translation"))),
            "summaries": sum(1 for f in pdfs if os.path.exists(gen_path(f, "summary"))),
            "labels_initial": catalog_is_initial(groups), "labels_n": nlab,
            "claude": {"found": bool(exe), "path": exe or "", "problem": claude_error() if engine() == "claude" else "",
                       "logged_in": os.path.isfile(os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")),   # 이 PC 의 기본 로그인 흔적 (내용은 읽지 않는다)
                       "own": sv["claude_own_account"], "own_dir": sv["claude_config_dir"], "own_logged_in": sv["claude_logged_in"]},
            "engine": engine(), "engines": ENGINES,
            "codex": {"found": sv["codex_found"], "path": sv["codex_path"], "version": sv["codex_version"], "logged_in": sv["codex_logged_in"],
                      "own": sv["codex_own_account"], "own_dir": sv["codex_home"], "problem": claude_error() if engine() == "codex" else "", "install_cmd": CODEX_INSTALL_CMD},
            "intake": {"watch": iv.get("watch") or "", "target": iv.get("target") or "", "enabled": iv.get("enabled")},
            "journals": sv["preferred_journals"], "journals_custom": sv["preferred_journals_custom"],
            "openalex_key": sv["openalex_api_key_set"], "elsevier_key": sv["elsevier_api_key_set"],
            "learn": learn_on,
            "other_devices": _other_devices_brief()}


def _other_devices_brief():
    """「처음 설정」 의 '다른 기기' 줄 — 켜져 있는지와 로그인해 둔 기기 수만 (파일만 읽는다; 자세한 것은 연결 도우미 /connect)"""
    try:
        rc = remote_cfg()
        ss = rc.get("sessions") if isinstance(rc.get("sessions"), dict) else {}
        return {"on": bool(rc.get("on") and rc.get("hash")), "n": len(ss)}
    except Exception:
        return {"on": False, "n": 0}


_UPDATE = {"t": 0.0, "data": None}
UPDATE_API = "https://api.github.com/repos/hiyunsang/Athenaeum/releases/latest"
RELEASES_URL = "https://github.com/hiyunsang/Athenaeum/releases"


def _ver_key(s):
    return tuple(int(x) for x in re.findall(r"\d+", str(s or ""))[:4]) or (0,)


def update_check(force=False):
    """GitHub Releases 의 최신 판 — ui.js 가 홈을 열 때 묻고(⚙ 일반 「새 판 알림」 으로 끌 수 있다) ⚙ 의 판 줄에도 보인다. 보내는 것은 요청 하나뿐.
    결과는 하루, 실패는 한 시간 메모리에 둔다(GitHub 의 익명 한도 시간당 60번). 인터넷이 없으면 ok=False 로 조용히. 2026-11-01"""
    now = time.time()
    d = _UPDATE["data"]
    if d is not None and not force and now - _UPDATE["t"] < (86400 if d.get("ok") else 3600):
        return d
    out = {"ok": False, "current": APP_VERSION, "url": RELEASES_URL}
    try:
        import urllib.request
        req = urllib.request.Request(UPDATE_API, headers={"User-Agent": "Athenaeum", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=6) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        tag = str(j.get("tag_name") or "").strip().lstrip("vV")
        zips = [a.get("browser_download_url") for a in (j.get("assets") or []) if str(a.get("name") or "").lower().endswith(".zip")]
        out.update(ok=True, latest=tag, newer=_ver_key(tag) > _ver_key(APP_VERSION), url=j.get("html_url") or RELEASES_URL,
                   name=str(j.get("name") or "")[:120], published=str(j.get("published_at") or "")[:10], zip=zips[0] if zips else "")
    except Exception as e:
        out["error"] = str(e)[:160]
    _UPDATE.update(t=now, data=out)
    return out


# ---------- 다른 기기에서 쓰기 — 로그인 · 원격 요청 가르기 · Tailscale · 올리기 · 백업 (2026-11-06) ----------
# 사용자: '아테네움 데이터베이스를 클라우드로 옮기고 집 컴퓨터나 노트북에서도 똑같이 … 로그인하거나 … 폰으로 웹앱으로'.
# 구조(Horarium DESIGN §27 과 같다): 서버와 데이터는 이 PC 한 곳에만 있고, 다른 기기는 Tailscale(내 기기끼리만 통하는 사설망)의 serve 가
# 127.0.0.1:PORT 로 넘겨 주는 요청으로 들어온다 — 서버는 계속 127.0.0.1 에만 묶여 있다. 이 PC 안의 요청은 그대로 통과하고, 밖에서 온 요청은
# 「다른 기기에서 열기」 가 켜져 있고 비밀번호로 로그인한 기기만 통과한다(꺼져 있으면 모두 거절). 데이터를 클라우드에 두 벌로 동기화하지 않는 까닭:
# 이 PC 의 서버가 늘 켜져 글을 쓰므로(읽기 기록·학습·수집) 두 PC 가 같은 폴더에 쓰면 충돌이 난다 — 클라우드는 한쪽 방향 백업으로만 쓴다.
import hmac
import secrets

SESSION_DAYS = 60
UPLOAD_DIR = os.path.join(os.path.dirname(ARCHIVE), "수집", "올리기")
_REMOTE_LOCK = threading.Lock()
_REMOTE_CACHE = {"mt": -1, "cfg": {}, "bad_t": 0}
_TL = threading.local()                 # 요청을 받는 스레드의 표시: remote = 이 PC 밖에서 온 요청
_LOGIN_FAILS = []                        # 로그인 실패 시각 — 10분에 8번이면 잠시 막는다
_SESS_SEEN = {}                          # 세션 → 마지막으로 쓴 시각 (메모리에만)
_FWD_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP",
                "Tailscale-User-Login", "Tailscale-User-Name", "CF-Connecting-IP", "CF-Ray")
_REMOTE_OPEN = {"/login", "/api/login", "/ui.css", "/favicon.ico", "/manifest.webmanifest"}      # 로그인 전에도 주는 것 (로그인 화면의 재료)
_REMOTE_BLOCK_POST = {"/api/remote", "/api/backup", "/api/settings", "/api/open", "/api/claude_install", "/api/claude_login", "/api/fonts", "/api/shelf", "/api/autotr"}
_LOCAL_ONLY_MSG = "이 기능은 Athenaeum 이 깔린 PC 에서만 됩니다"
MANIFEST = {"name": "Athenaeum", "short_name": "Athenaeum", "start_url": "/m", "scope": "/", "display": "standalone", "lang": "ko",
            "background_color": "#ffffff", "theme_color": "#ffffff", "description": "연구실 PC 의 Athenaeum 을 휴대폰에서 — 이어 읽기 · 서재 · 공부 · 연구 노트",
            "icons": [{"src": "/logo/icon-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/logo/icon-512.png", "sizes": "512x512", "type": "image/png"},
                      # 안드로이드 홈 화면은 아이콘을 원·둥근 네모로 깎는다 — 투명 아이콘이면 크롬이 흰 원판을 깔고, maskable 이 있으면 그것을 꽉 채워 깎는다
                      # (불투명 아이보리 바탕, A 는 가운데 80% 원 안; 아이폰은 manifest 가 아니라 각 화면의 apple-touch-icon = touch-180.png. make_logo.py touch, 2026-11-08)
                      {"src": "/logo/maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
                      {"src": "/logo/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}

_os_startfile = getattr(os, "startfile", None)


def _guarded_startfile(*a, **k):
    """다른 기기에서 온 요청으로는 이 PC 의 파일·폴더·프로그램을 열지 않는다 (원고·수집의 '열기' 단추가 os.startfile 을 부른다)"""
    if getattr(_TL, "remote", False):
        raise PermissionError(_LOCAL_ONLY_MSG)
    return _os_startfile(*a, **k)


if _os_startfile:
    os.startfile = _guarded_startfile


DEVICES_PATH = os.path.join(BASE, "기기설정.json")     # 다른 기기에서 열기·백업의 상태. 비공개(git·배포판·백업에서 뺀다). 설정.json(API 키)과 따로 둔다 — 로그인·백업 기록이 그 파일을 건드리지 않게


def _dev_read_strict(recover=False):
    """기기설정.json 을 엄격히 읽는다. 파일이 없으면 {}. 읽는 순간이 저장과 겹쳤으면 잠깐 뒤 다시 읽고, 끝내 못 읽으면 예외 —
    못 읽은 것을 '비어 있다' 로 보고 그 위에 쓰면 비밀번호 확인값·로그인된 기기 목록이 지워진다.
    recover: 글이 깨진 채 그대로면(손으로 고치다 깨뜨린 경우 — 저장은 늘 통째로 바꿔치기라 반쯤 쓴 파일은 생기지 않는다) 그 파일을 옆에 남기고 {} 에서 다시 시작한다."""
    last = None
    for i in range(8):
        try:
            if not os.path.isfile(DEVICES_PATH):
                return {}
            with open(DEVICES_PATH, encoding="utf-8") as f:
                raw = f.read()
            d = json.loads(raw) if raw.strip() else {}
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05)
    if recover and isinstance(last, ValueError):
        try:
            os.replace(DEVICES_PATH, "%s.깨짐_%s" % (DEVICES_PATH, time.strftime("%Y%m%d_%H%M%S")))
            return {}
        except OSError:
            pass
    raise RuntimeError("기기 설정 파일을 읽지 못했습니다 (%s)" % last)


def _dev_cfg():
    """기기설정.json 전체 (파일이 바뀌었을 때만 다시 읽는다). 못 읽으면 지난 값을 쓴다 — 처음부터 못 읽었으면 {} 라 다른 기기에서는 열리지 않는다(닫힌 쪽이 기본)."""
    try:
        st = os.stat(DEVICES_PATH)
        mt = (st.st_mtime_ns, st.st_size)
    except OSError:
        _REMOTE_CACHE.update(mt=None, cfg={})
        return _REMOTE_CACHE["cfg"]
    if _REMOTE_CACHE["mt"] != mt and time.time() - _REMOTE_CACHE["bad_t"] > 3:
        try:
            _REMOTE_CACHE.update(mt=mt, cfg=_dev_read_strict(), bad_t=0)
        except Exception:
            _REMOTE_CACHE["bad_t"] = time.time()      # 깨진 파일을 요청마다 다시 읽지 않게 — 3초 뒤에 다시 본다
    return _REMOTE_CACHE["cfg"]


def remote_cfg():
    r = _dev_cfg().get("remote")
    return r if isinstance(r, dict) else {}


def _settings_change(key, change):
    """기기설정.json 의 한 갈래(remote · backup)를 고친다 — 잠금 안에서 엄격히 다시 읽어 그 갈래만 바꾸고 통째로 바꿔치기(save_json). 못 읽으면 쓰지 않고 예외."""
    with _REMOTE_LOCK:
        d = _dev_read_strict(recover=True)
        r = dict(d[key]) if isinstance(d.get(key), dict) else {}
        change(r)
        d[key] = r
        save_json(DEVICES_PATH, d)
        _REMOTE_CACHE.update(mt=-1, bad_t=0)
        return r


def _pw_hash(pw, salt, it=200000):
    return hashlib.pbkdf2_hmac("sha256", str(pw).encode("utf-8"), bytes.fromhex(salt), int(it)).hex()


def remote_set_password(pw):
    pw = str(pw or "")
    if len(pw) < 8:
        return {"error": "비밀번호는 8자 이상이어야 합니다"}
    salt = secrets.token_hex(16)
    _settings_change("remote", lambda r: r.update(salt=salt, hash=_pw_hash(pw, salt), iter=200000, sessions={}))   # 비밀번호를 바꾸면 로그인된 기기는 모두 풀린다
    _SESS_SEEN.clear()
    return {"ok": True}


def is_local_request(h):
    """이 PC 안에서 온 요청인가. 서버는 127.0.0.1 에만 묶여 있으므로 밖의 요청은 이 PC 의 중계(tailscale serve 같은 것)를 거쳐 온다 —
    그런 요청은 상대가 127.0.0.1 이어도 Host 가 localhost 가 아니거나 넘겨 준 흔적(X-Forwarded-* 등)이 있다. 하나라도 걸리면 밖의 요청으로 본다."""
    peer = (getattr(h, "client_address", None) or ("",))[0]
    if peer not in ("127.0.0.1", "::1"):
        return False
    host = (h.headers.get("Host") or "").strip().lower()
    name = host[:host.find("]") + 1] if host.startswith("[") else host.split(":")[0]
    if name not in ("localhost", "127.0.0.1", "[::1]", ""):
        return False
    for k in _FWD_HEADERS:
        if h.headers.get(k):
            return False
    return True


def _cookie_token(h):
    m = re.search(r"(?:^|;\s*)ath_s=([A-Za-z0-9_\-]{20,200})", h.headers.get("Cookie") or "")
    return m.group(1) if m else ""


def _tok_key(tok):
    return hashlib.sha256(str(tok).encode("ascii", "ignore")).hexdigest()


def _session_ok(tok):
    if not tok:
        return False
    k = _tok_key(tok)
    s = (remote_cfg().get("sessions") or {}).get(k)
    if not isinstance(s, dict) or time.time() - float(s.get("t") or 0) > SESSION_DAYS * 86400:
        return False
    _SESS_SEEN[k] = time.time()
    return True


def remote_login(h, body):
    """(상태 코드, 답, Set-Cookie 값) — 비밀번호가 맞으면 이 기기의 세션을 만든다"""
    rc = remote_cfg()
    if not rc.get("on") or not rc.get("hash"):
        return 403, {"error": "다른 기기에서 여는 것이 꺼져 있습니다"}, None
    now = time.time()
    _LOGIN_FAILS[:] = [t for t in _LOGIN_FAILS if now - t < 600]
    if len(_LOGIN_FAILS) >= 8:
        return 429, {"error": "로그인 시도가 너무 많습니다 — 10분 뒤에 다시 해 주세요"}, None
    try:
        good = hmac.compare_digest(_pw_hash(str(body.get("password") or ""), rc.get("salt") or "00", rc.get("iter") or 200000), str(rc.get("hash")))
    except Exception:
        good = False
    if not good:
        _LOGIN_FAILS.append(now)
        time.sleep(0.6)
        return 401, {"error": "비밀번호가 맞지 않습니다"}, None
    tok = secrets.token_urlsafe(32)
    k = _tok_key(tok)
    ua = (h.headers.get("User-Agent") or "")[:120]
    ip = (h.headers.get("X-Forwarded-For") or (h.client_address or ("",))[0] or "")[:60]

    def ch(r):
        ss = r.get("sessions") if isinstance(r.get("sessions"), dict) else {}
        ss = {a: b for a, b in ss.items() if isinstance(b, dict) and now - float(b.get("t") or 0) < SESSION_DAYS * 86400}
        ss[k] = {"t": now, "ua": ua, "ip": ip}
        for old in sorted(ss, key=lambda a: ss[a].get("t", 0))[:max(0, len(ss) - 12)]:
            ss.pop(old, None)
        r["sessions"] = ss
    _settings_change("remote", ch)
    secure = "; Secure" if (h.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
    return 200, {"ok": True}, "ath_s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (tok, SESSION_DAYS * 86400, secure)


def remote_logout(h):
    tok = _cookie_token(h)
    if tok:
        k = _tok_key(tok)
        _settings_change("remote", lambda r: (r.get("sessions") or {}).pop(k, None))
        _SESS_SEEN.pop(k, None)


def _ua_short(ua):
    ua = str(ua or "")
    dev = "iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua else "Windows" if "Windows" in ua else "Mac" if "Mac OS" in ua else "기기"
    br = "Edge" if "Edg/" in ua else "Chrome" if "Chrome/" in ua else "Safari" if "Safari/" in ua else "Firefox" if "Firefox/" in ua else ""
    return (dev + (" · " + br if br else "")).strip()


def remote_view(is_remote, fresh=False):
    rc = remote_cfg()
    out = {"on": bool(rc.get("on")), "has_password": bool(rc.get("hash")), "remote": bool(is_remote), "port": PORT, "session_days": SESSION_DAYS}
    if not is_remote:      # 기기 목록·주소는 이 PC 에서만 보인다
        ss = rc.get("sessions") if isinstance(rc.get("sessions"), dict) else {}
        out["sessions"] = sorted(({"t": s.get("t"), "dev": _ua_short(s.get("ua")), "ip": s.get("ip", ""), "seen": _SESS_SEEN.get(k)} for k, s in ss.items() if isinstance(s, dict)),
                                 key=lambda x: -(x.get("t") or 0))
        out["tailscale"] = tailscale_view(fresh)
        out["keeper"] = keeper_view(fresh)
    return out


# ---- Tailscale: 설치·로그인은 사용자가 하고, 여기서는 상태를 보고 serve(사설망 → 127.0.0.1:PORT)만 건다. 인터넷 공개(Funnel)는 쓰지 않는다 ----
_TS = {"t": 0, "v": None}


def find_tailscale():
    for p in (r"C:\Program Files\Tailscale\tailscale.exe", r"C:\Program Files (x86)\Tailscale\tailscale.exe"):
        if os.path.isfile(p):
            return p
    return shutil.which("tailscale")


def _ts_run(exe, *args, timeout=25):
    try:
        r = subprocess.run([exe] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **_no_window())
        return r.returncode, ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired as e:      # 기다리다 끊겼어도 그때까지 찍힌 글은 돌려준다 (처음 쓸 때 관리 화면에서 허락하라는 주소가 찍힐 수 있다)
        part = ((e.stdout or b"") + (e.stderr or b"")).decode("utf-8", "replace").strip()
        return 124, ("%d초 안에 끝나지 않았습니다. " % timeout) + part
    except Exception as e:
        return 1, "%s: %s" % (type(e).__name__, e)


def tailscale_view(fresh=False):
    now = time.time()
    if not fresh and _TS["v"] is not None and now - _TS["t"] < 20:
        return _TS["v"]
    exe = find_tailscale()
    v = {"found": bool(exe), "running": False, "state": "", "name": "", "dns": "", "ips": [], "serving": False, "urls": []}
    if exe:
        rc, out = _ts_run(exe, "status", "--json", timeout=10)
        try:
            st = json.loads(out)
        except Exception:
            st = None
        if rc == 0 and isinstance(st, dict):
            v["state"] = str(st.get("BackendState") or "")
            v["running"] = v["state"] == "Running"
            me = st.get("Self") or {}
            v["ips"] = [ip for ip in (me.get("TailscaleIPs") or []) if "." in str(ip)]
            v["dns"] = str(me.get("DNSName") or "").rstrip(".")
            v["name"] = v["dns"].split(".")[0] if v["dns"] else str(me.get("HostName") or "")
        if v["running"]:
            rc, out = _ts_run(exe, "serve", "status", timeout=10)
            v["serving"] = ("127.0.0.1:%d" % PORT) in out
            # tailscale serve 는 요청의 이름(Host)으로 갈라 넘긴다 — 100.x 주소로 열면 404 다(2026-11-06 실제로 확인).
            # 그래서 짧은 이름 주소와, 그 이름이 안 풀리는 기기를 위한 긴 이름(…ts.net) 주소만 보인다.
            if v["name"]:
                v["urls"] = ["http://%s:%d" % (v["name"], PORT)]
                if v["dns"] and v["dns"] != v["name"]:
                    v["urls"].append("http://%s:%d" % (v["dns"], PORT))
    _TS.update(t=now, v=v)
    return v


def tailscale_serve(on=True):
    exe = find_tailscale()
    if not exe:
        return {"error": "Tailscale 이 이 PC 에 설치되어 있지 않습니다 — tailscale.com/download 에서 받아 설치하고 로그인한 뒤 다시 눌러 주세요"}
    if not tailscale_view(True).get("running"):
        return {"error": "Tailscale 이 로그인(연결)되어 있지 않습니다 — 작업 표시줄의 Tailscale 아이콘에서 로그인한 뒤 다시 눌러 주세요"}
    if on:
        rc, out = _ts_run(exe, "serve", "--bg", "--http=%d" % PORT, "http://127.0.0.1:%d" % PORT, timeout=40)
    else:
        rc, out = _ts_run(exe, "serve", "--http=%d" % PORT, "off", timeout=40)
    _TS["v"] = None
    return {"ok": True, "out": out[:600]} if rc == 0 else {"error": "설정하지 못했습니다: " + out[:400]}


# ---- 서버 지킴이: 윈도우 작업 스케줄러가 5분마다 keeper.py 를 불러, 서버가 꺼져 있으면 다시 켠다 (⚙ 설정 → 기기) ----
# 2026-11-06: Claude 데스크톱 앱이 새벽에 자동 업데이트되면서 서버가 같이 닫혀 9시간 꺼져 있었다. 다른 기기에서 열 때는 꺼진 서버를 다시 켤 길이 없다.
KEEPER_TASK = "AthenaeumKeeper"
_KEEPER = {"t": 0, "v": None}
_KEEPER_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Athenaeum: every 5 minutes, start the local server again if it is not running. Turn off in Athenaeum settings (Devices).</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>%(user)s</UserId>
      <Delay>PT2M</Delay>
    </LogonTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>%(user)s</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%(pyw)s</Command>
      <Arguments>"%(script)s"</Arguments>
      <WorkingDirectory>%(cwd)s</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args, timeout=40):
    try:
        r = subprocess.run(["schtasks"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **_no_window())
        return r.returncode, ((r.stdout or b"") + (r.stderr or b"")).decode("mbcs", "replace")
    except subprocess.TimeoutExpired:
        return 124, "시간 초과"
    except Exception as e:
        return 1, "%s: %s" % (type(e).__name__, e)


def keeper_view(fresh=False):
    """지킴이가 작업 스케줄러에 등록돼 있는가. mine = 이 폴더의 keeper.py 를 부르는 작업인가(다른 폴더의 Athenaeum 것이면 False)."""
    now = time.time()
    if not fresh and _KEEPER["v"] is not None and now - _KEEPER["t"] < 30:
        return _KEEPER["v"]
    rc, out = _schtasks("/Query", "/TN", KEEPER_TASK, "/XML")
    on = rc == 0 and "<Task" in out
    v = {"on": on, "mine": on and os.path.join(BASE, "keeper.py").lower() in out.lower(), "every": 5}
    try:      # 마지막으로 한 일 (켰을 때와 이상할 때만 적힌다)
        with open(os.path.join(os.path.dirname(ARCHIVE), "수집", "지킴이기록.txt"), encoding="utf-8") as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        v["last"] = lines[-1][:200] if lines else ""
        v["n"] = len(lines)
    except OSError:
        v["last"], v["n"] = "", 0
    _KEEPER.update(t=now, v=v)
    return v


def keeper_set(on):
    from xml.sax.saxutils import escape as _xe
    _KEEPER["v"] = None
    if not on:
        rc, out = _schtasks("/Delete", "/TN", KEEPER_TASK, "/F")
        if rc != 0 and keeper_view(True)["on"]:
            return {"error": "지킴이를 끄지 못했습니다: " + out.strip()[:200]}
        return {"ok": True}
    script = os.path.join(BASE, "keeper.py")
    if not os.path.isfile(script):
        return {"error": "keeper.py 가 없습니다"}
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.isfile(pyw):
        pyw = sys.executable
    user = os.environ.get("USERNAME") or ""
    if os.environ.get("USERDOMAIN"):
        user = os.environ["USERDOMAIN"] + "\\" + user
    if not user:
        return {"error": "윈도우 사용자 이름을 알 수 없어 등록하지 못했습니다"}
    xml = _KEEPER_XML % {"user": _xe(user), "pyw": _xe(pyw), "script": _xe(script), "cwd": _xe(BASE)}
    tmp = os.path.join(tempfile.gettempdir(), "athenaeum_keeper_%d.xml" % os.getpid())
    try:
        with open(tmp, "w", encoding="utf-16") as f:
            f.write(xml)
        rc, out = _schtasks("/Create", "/TN", KEEPER_TASK, "/XML", tmp, "/F")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    if rc != 0:
        return {"error": "작업 스케줄러에 등록하지 못했습니다: " + out.strip()[:240]}
    return {"ok": True}


# ---- 백업: 데이터를 고른 폴더(Google Drive 같은 클라우드 폴더)에 한쪽 방향으로 복사한다. 바뀐 파일만, 지운 파일은 백업에서 지우지 않는다 ----
BACKUP_DIRS = ("논문모음", "번역", "메모", "원고", "공부", "연구노트", "단어장", "관련맵", "수집", "글꼴")
BACKUP_FILES = (("paper-search", "tags.json"), ("paper-search", "labels.json"), ("paper-search", "수집설정.json"), ("", "읽기기록.json"), ("", "읽을논문.json"))   # 설정.json(API 키)·기기설정.json(비밀번호 확인값·로그인된 기기)은 뺀다
_BACKUP = {"running": False, "stop": False, "done": 0, "total": 0, "copied": 0, "bytes": 0, "err": "", "t0": 0, "cur": ""}
_BACKUP_LOCK = threading.Lock()


def backup_cfg():
    b = _dev_cfg().get("backup")
    return b if isinstance(b, dict) else {}


def backup_view():
    b = backup_cfg()
    v = {"dir": b.get("dir") or "", "auto": bool(b.get("auto")), "last": b.get("last") or None}
    v.update({k: _BACKUP[k] for k in ("running", "done", "total", "copied", "bytes", "err", "cur")})
    return v


def _backup_dir_error(dest):
    if not dest or not os.path.isabs(dest):
        return "폴더의 전체 경로를 적어 주세요 (예: 드라이브 글자부터)"
    root = os.path.normcase(os.path.abspath(os.path.dirname(ARCHIVE)))
    d = os.path.normcase(os.path.abspath(dest))
    if d == root or d.startswith(root + os.sep) or root.startswith(d + os.sep):
        return "백업 폴더는 Athenaeum 폴더의 안이나 위가 아닌 다른 곳이어야 합니다"
    return ""


def backup_set(body):
    ch = {}
    if "dir" in body:
        dest = str(body.get("dir") or "").strip().strip('"')
        if dest:
            err = _backup_dir_error(dest)
            if err:
                return {"error": err}
            try:
                os.makedirs(dest, exist_ok=True)
            except OSError as e:
                return {"error": "그 폴더를 만들거나 열 수 없습니다: %s" % str(e)[:120]}
        ch["dir"] = dest
    if "auto" in body:
        ch["auto"] = bool(body.get("auto"))
    _settings_change("backup", lambda b: b.update(ch))
    return {"ok": True}


def _backup_items():
    root = os.path.dirname(ARCHIVE)
    items = []
    for d in BACKUP_DIRS:
        sd = os.path.join(root, d)
        if not os.path.isdir(sd):
            continue
        for dp, dns, fns in os.walk(sd):
            if dp == sd:
                skip = {"논문모음": ("_중복사본",), "수집": ("받기", "올리기"), "번역": ("_옛판",)}.get(d, ())   # _옛판 = 자동 번역이 다시 만들기 전에 둔 옛 번역 (백업에는 새 번역만)
                dns[:] = [x for x in dns if x not in skip]
            dns[:] = [x for x in dns if x != "__pycache__"]
            rel = os.path.relpath(dp, root)
            for f in fns:
                if f.endswith((".tmp", ".athtmp")) or f.startswith("~$"):
                    continue
                items.append((os.path.join(dp, f), os.path.join(rel, f)))
    for sub, f in BACKUP_FILES:
        p = os.path.join(root, sub, f) if sub else os.path.join(root, f)
        if os.path.isfile(p):
            items.append((p, os.path.join(sub, f) if sub else f))
    return items


def backup_run(dest=None):
    """바뀐 파일만 백업 폴더에 복사한다. 돌려주는 값 = 기록 {t, files, copied, bytes, errors, sec, stopped} 또는 {error}"""
    dest = dest or backup_cfg().get("dir")
    err = _backup_dir_error(dest or "")
    if err:
        return {"error": "백업 폴더가 정해지지 않았습니다" if not dest else err}
    if not os.path.isdir(dest):
        return {"error": "백업 폴더를 찾을 수 없습니다 (드라이브가 연결돼 있는지 확인): " + dest}
    if not _BACKUP_LOCK.acquire(False):
        return {"error": "이미 백업하는 중입니다"}
    try:
        _BACKUP.update(running=True, stop=False, done=0, total=0, copied=0, bytes=0, err="", t0=time.time(), cur="")
        items = _backup_items()
        _BACKUP["total"] = len(items)
        errs = 0
        for src, rel in items:
            if _BACKUP["stop"] or errs > 50:
                break
            _BACKUP["done"] += 1
            dst = os.path.join(dest, rel)
            try:
                ss = os.stat(src)
                try:
                    ds = os.stat(dst)
                except OSError:
                    ds = None
                if ds is not None and ds.st_size == ss.st_size and ds.st_mtime >= ss.st_mtime - 2:
                    continue
                _BACKUP["cur"] = rel
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + ".athtmp"
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
                try:
                    os.utime(dst, (ss.st_atime, ss.st_mtime))
                except OSError:
                    pass
                _BACKUP["copied"] += 1
                _BACKUP["bytes"] += ss.st_size
            except Exception as e:
                errs += 1
                _BACKUP["err"] = "%s — %s" % (rel, str(e)[:120])
        rec = {"t": time.time(), "files": len(items), "copied": _BACKUP["copied"], "bytes": _BACKUP["bytes"], "errors": errs,
               "sec": int(time.time() - _BACKUP["t0"]), "stopped": bool(_BACKUP["stop"]), "host": socket.gethostname(), "dir": dest}
        _settings_change("backup", lambda b: b.update(last=rec))
        try:
            with open(os.path.join(dest, "_Athenaeum_백업기록.json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
        return rec
    finally:
        _BACKUP["running"] = False
        _BACKUP["cur"] = ""
        _BACKUP_LOCK.release()


def backup_loop():
    """「매일 자동으로」: 마지막 백업이 20시간 넘었고 새벽 3~7시이거나, 36시간 넘게 못 했으면 한 번"""
    time.sleep(180)
    while True:
        try:
            b = backup_cfg()
            if b.get("auto") and b.get("dir") and not _BACKUP["running"]:
                age = time.time() - float((b.get("last") or {}).get("t") or 0)
                if (age > 20 * 3600 and 3 <= time.localtime().tm_hour < 7) or age > 36 * 3600:
                    backup_run()
        except Exception:
            pass
        time.sleep(1200)


_GZIP_TYPES = {"application/json", "text/html", "text/plain", "text/css", "application/javascript", "text/javascript", "image/svg+xml", "application/manifest+json"}


class _Server(ThreadingHTTPServer):
    request_queue_size = 64      # 기본 5 — 요청이 한꺼번에 몰리면(여러 기기·여러 창) 일부가 응답 없이 끊겼다
    allow_reuse_address = False  # HTTPServer 의 기본은 켬인데, 윈도우에서는 그러면 두 프로세스가 같은 포트에 함께 묶인다(서버가 둘 뜬다). 끄면 둘째는 묶지 못하고(10048), 죽인 뒤 다시 켜는 데는 지장이 없다 (2026-11-11 시험)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        # 다른 기기(휴대폰·집 PC)로 보내는 글 응답은 줄여 보낸다 — 서재 목록 300 KB → 50 KB, 공부 장 470 KB → 140 KB (2026-11-06). 이 PC 안의 요청은 그대로.
        gz = (getattr(self, "_remote", False) and len(data) > 1400 and ctype.split(";")[0].strip() in _GZIP_TYPES
              and "gzip" in (self.headers.get("Accept-Encoding") or "").lower())
        if gz:
            data = gzip.compress(data, 5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        # 화면 코드(HTML/JS/CSS)는 캐시 금지 — 새로고침하면 항상 최신 기능이 뜨도록 (글꼴은 별도 경로에서 캐시함)
        if ctype.startswith("text/html") or "javascript" in ctype or ctype.startswith("text/css"):
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass

    # ---- 다른 기기에서 쓰기 (2026-11-06) ----
    def _gate(self, method):
        """이 PC 밖에서 온 요청은 「다른 기기에서 열기」 가 켜져 있고 로그인한 기기만 통과한다. 이 PC 안의 요청은 그대로. 통과하면 True"""
        local = is_local_request(self)
        self._remote = _TL.remote = not local
        self._preauth = False         # 로그인 없이 열려 있는 길로 들어온 요청인가 (do_POST 가 본문 크기를 줄여 받는다)
        if method == "POST":
            # 브라우저는 POST 에 Origin(그 화면의 주소)을 붙인다. 다른 사이트의 화면이 이 서버로 보내는 요청은 받지 않는다 — 이 PC 안에서도, 로그인한 기기에서도.
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin:
                mine = {(self.headers.get(k) or "").strip().lower() for k in ("Host", "X-Forwarded-Host")} - {""}
                if origin == "null" or urlparse(origin).netloc not in mine:
                    self._send(403, {"error": "다른 사이트에서 보낸 요청은 받지 않습니다"})
                    return False
        if local:
            return True
        path = urlparse(self.path).path
        rc = remote_cfg()
        if not rc.get("on") or not rc.get("hash"):
            self._deny(403, "이 Athenaeum 은 다른 기기에서 여는 것이 꺼져 있습니다. Athenaeum 이 깔린 PC 의 ⚙ 설정 → 기기 → 연결 도우미 에서 켭니다.", path)
            return False
        if path in _REMOTE_OPEN or path.startswith(("/logo/", "/fonts/")):
            self._preauth = True
            return True
        if _session_ok(_cookie_token(self)):
            if method == "POST" and path in _REMOTE_BLOCK_POST:
                self._send(403, {"error": _LOCAL_ONLY_MSG})
                return False
            return True
        if method == "POST" or path.startswith("/api/"):
            self._send(401, {"error": "로그인이 필요합니다", "login": True})
        else:
            from urllib.parse import quote
            self.send_response(302)
            self.send_header("Location", "/login?next=" + quote(self.path, safe=""))
            self.send_header("Content-Length", "0")
            self.end_headers()
        return False

    def _deny(self, code, msg, path):
        if path.startswith("/api/"):
            return self._send(code, {"error": msg})
        page = ("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>Athenaeum</title>"
                "<body style='font-family:system-ui,sans-serif;max-width:520px;margin:18vh auto;padding:0 20px;line-height:1.7;color:#333'>"
                "<h3>Athenaeum</h3><p>%s</p></body>") % html_mod.escape(msg)
        self._send(code, page.encode("utf-8"), "text/html; charset=utf-8")

    def _json_cookie(self, code, out, cookie):
        data = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def _remote_get(self, url):
        if url.path == "/login":
            if not self._remote:      # 이 PC 에서는 로그인이 필요 없다
                self.send_response(302); self.send_header("Location", "/"); self.send_header("Content-Length", "0"); self.end_headers()
                return
            with open(os.path.join(BASE, "login.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/m":          # 휴대폰용 화면 (서재 · 읽기 · 메모 · 공부 장)
            with open(os.path.join(BASE, "m.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/manifest.webmanifest":
            return self._send(200, json.dumps(MANIFEST).encode("utf-8"), "application/manifest+json")
        if url.path == "/api/remote":
            return self._send(200, remote_view(self._remote, "check" in parse_qs(url.query)))
        if url.path == "/api/backup":
            if self._remote:
                return self._send(403, {"error": _LOCAL_ONLY_MSG})
            return self._send(200, backup_view())
        if url.path == "/connect":    # 다른 기기 연결 도우미 — Tailscale 깔기부터 휴대폰에서 열기까지 차례로 (paper-search\connect.html, 2026-11-11). 설정은 있던 /api/remote 그대로
            with open(os.path.join(BASE, "connect.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/api/qr":     # 주소 한 줄을 QR 그림(SVG)으로 — 연결 도우미가 휴대폰에 줄 주소. 그림만 만들고 어디에도 적지 않는다
            t = (parse_qs(url.query).get("text") or [""])[0][:200]
            svg = qrmin.svg(t) if t.strip() else None
            if not svg:
                return self._send(404, {"error": "QR 로 그릴 수 없습니다 (비었거나 너무 깁니다)"})
            return self._send(200, svg.encode("utf-8"), "image/svg+xml")

    def _remote_post(self, body):
        p = self.path
        if p == "/api/login":
            try:
                code, out, cookie = remote_login(self, body)
            except Exception as e:
                code, out, cookie = 503, {"error": "지금은 로그인하지 못했습니다 — 잠시 뒤 다시 해 주세요 (%s)" % str(e)[:80]}, None
            return self._json_cookie(code, out, cookie)
        if p == "/api/logout":
            try:
                remote_logout(self)
            except Exception:
                pass
            return self._json_cookie(200, {"ok": True}, "ath_s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
        if self._remote:              # 아래는 이 PC 에서만 (_gate 가 먼저 막지만 한 번 더)
            return self._send(403, {"error": _LOCAL_ONLY_MSG})
        try:
            return self._remote_admin(p, body)
        except Exception as e:
            return self._send(200, {"error": "설정을 저장하지 못했습니다: %s" % str(e)[:160], "result": {"error": str(e)[:160]}})

    def _remote_admin(self, p, body):
        op = body.get("op")
        if p == "/api/remote":
            if op == "password":
                r = remote_set_password(body.get("password"))
            elif op == "on":
                on = bool(body.get("on"))
                if on and not remote_cfg().get("hash"):
                    r = {"error": "먼저 비밀번호를 정해 주세요"}
                else:
                    _settings_change("remote", lambda x: x.update(on=on))
                    r = {"ok": True}
            elif op == "logout_all":
                _settings_change("remote", lambda x: x.update(sessions={}))
                _SESS_SEEN.clear()
                r = {"ok": True}
            elif op == "serve":
                r = tailscale_serve(bool(body.get("on", True)))
            elif op == "keeper":
                r = keeper_set(bool(body.get("on")))
            else:
                r = {"error": "bad op"}
            v = remote_view(False, True)
            v["result"] = r
            return self._send(200, v)
        if p == "/api/backup":
            if op == "set":
                r = backup_set(body)
            elif op == "run":
                if _BACKUP["running"]:
                    r = {"error": "이미 백업하는 중입니다"}
                else:
                    err = _backup_dir_error(backup_cfg().get("dir") or "")
                    if err:
                        r = {"error": "백업 폴더를 먼저 정해 주세요" if not backup_cfg().get("dir") else err}
                    else:
                        threading.Thread(target=backup_run, daemon=True).start()
                        time.sleep(0.3)
                        r = {"ok": True}
            elif op == "stop":
                _BACKUP["stop"] = True
                r = {"ok": True}
            else:
                r = {"error": "bad op"}
            v = backup_view()
            v["result"] = r
            return self._send(200, v)

    def _upload(self):
        """PDF 올리기 — 다른 기기에서 받은 논문이나 끌어다 놓은 파일. 본문 = PDF 바이트, ?name=파일 이름.
        수집과 같은 판정(본문의 DOI·파일 이름의 PII → Crossref → 제목 대조)으로 보관소에 넣고, 확인 안 되면 지우지 않고 수집/올리기/_확인필요 에 둔다"""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length <= 0 or length > 200 * 1024 * 1024:
            return self._send(400, {"error": "파일이 없거나 200 MB 를 넘습니다"})
        q = parse_qs(urlparse(self.path).query)
        name = os.path.basename(unquote(q.get("name", ["paper.pdf"])[0]).replace("\\", "/")) or "paper.pdf"
        name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name)[:150]
        if not name.lower().endswith(".pdf"):
            name += ".pdf"
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        dest = intake.unique_path(UPLOAD_DIR, name)
        remain, first = length, True
        try:
            with open(dest, "wb") as f:
                while remain > 0:
                    chunk = self.rfile.read(min(1 << 20, remain))
                    if not chunk:
                        break
                    if first:
                        first = False
                        if chunk.lstrip()[:5] != b"%PDF-":
                            raise ValueError("PDF 파일이 아닙니다")
                    f.write(chunk)
                    remain -= len(chunk)
            if remain > 0:
                raise ValueError("전송이 끊겼습니다")
        except Exception as e:
            try:
                os.remove(dest)       # 방금 내가 만든, 다 받지 못한 파일
            except OSError:
                pass
            return self._send(400, {"error": str(e)[:200]})
        # ?doi= — 화면이 어느 논문의 PDF 인지 알 때(폰의 「받은 PDF 올리기」)의 실마리. 본문에 DOI 가 안 적힌 옛 논문도 넣을 수 있게 하되 엄격하게(strict):
        # 그 DOI 의 제목 전체가 PDF 앞쪽 글에 있을 때만 받아들이므로, 엉뚱한 파일을 골라도 그 논문 이름으로 들어가지 않는다(그때는 PDF 자신의 DOI 로 판정)
        hint = _doi_plain(unquote(q.get("doi", [""])[0]))[:200]
        r = intake.ingest(dest, doi=hint if re.match(r"^10\.\d{4,9}/\S+$", hint) else "", title="", strict=True)
        if r.get("file"):
            threading.Thread(target=refresh_new_papers, daemon=True).start()
            return self._send(200, {"ok": True, "file": r["file"], "dup": bool(r.get("dup"))})
        return self._send(200, {"error": r.get("error") or "보관소에 넣지 못했습니다"})

    def do_GET(self):
        if not self._gate("GET"):
            return
        url = urlparse(self.path)
        if url.path in ("/login", "/m", "/manifest.webmanifest", "/api/remote", "/api/backup", "/connect", "/api/qr"):
            return self._remote_get(url)
        if url.path in ("/", "/index.html") and "desktop" not in url.query and re.search(r"Mobi|Android|iPhone", self.headers.get("User-Agent") or ""):
            self.send_response(302); self.send_header("Location", "/m"); self.send_header("Content-Length", "0"); self.end_headers()   # 휴대폰은 폰용 화면으로 (PC 화면은 /?desktop=1)
            return
        if url.path == "/ms" or url.path.startswith("/api/ms") or url.path.startswith("/fig/"):
            return ms.handle_get(self, url)
        if url.path in ("/vocab", "/vocab/quiz") or url.path.startswith("/api/vocab"):
            return vocab.handle_get(self, url)
        if url.path == "/study" or url.path.startswith("/api/study"):
            return study.handle_get(self, url)
        if url.path == "/learn" or url.path.startswith("/api/learn"):
            return corpus.handle_get(self, url)   # 서재 학습
        if url.path in ("/api/refs", "/api/refs/doi"):
            return paperrefs.handle_get(self, url)   # 논문의 참고문헌 목록 · 항목의 DOI 찾기
        if url.path == "/api/shelf":
            return shelf.handle_get(self, url)    # Claude 채팅이 보는 폴더
        if url.path == "/api/autotr":
            return autotr.handle_get(self, url)   # 자동 번역의 상태 (⚙ 설정 → AI)
        if url.path == "/api/fieldmap":       # 분야 지도 (2026-11-26)
            return fieldmap.handle_get(self, url)
        if url.path == "/api/claude_usage":   # 마지막 Claude 호출이 알려 준 구독 사용량 (2026-11-26). session_env = 서버가 Claude 세션에서 물려받은 변수 이름(있으면 claude_env 가 걸러 낸다 — 진단용)
            return self._send(200, dict(claude_usage(), session_env=session_env_names()))
        if url.path == "/api/libindex":
            return self._send(200, libindex.status())   # 서재 문장 색인의 상태 (연구 노트의 「Claude 가 아는 것」)
        if url.path == "/notes" or url.path.startswith("/api/notes/") or (url.path == "/api/notes" and "file" not in parse_qs(url.query)):
            return notes.handle_get(self, url)   # 읽기 화면의 논문 메모 /api/notes?file= 는 아래 옛 라우트로 — 접두사로 넘기다 가로채 읽기 창이 '불러오는 중'에서 멈췄다(2026-10-08~09)
        if url.path == "/api/intake":
            return self._send(200, intake.view())
        if url.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/labels":
            with open(os.path.join(BASE, "labels.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/labels":
            counts, n = label_counts()
            self._send(200, {"groups": load_json(LABELS_PATH, {}), "counts": counts, "papers": n, "reclass": dict(_reclass)})
        elif url.path == "/api/data":
            with _lock:
                tags = load_json(TAGS_PATH, {})
            # 새 파일이 있거나, Claude 분류에 실패해 재시도가 남은 논문이 있으면 백그라운드로 분류
            classifying = _refreshing.is_set()
            classifying_n = sum(1 for f in archive_pdfs() if f not in tags) +                 sum(1 for e in tags.values() if 0 < e.get("claude_tries", 0) < 3 and not e.get("rejected"))
            if classifying_n:
                threading.Thread(target=refresh_new_papers, daemon=True).start()
                classifying = True
            papers = []
            readlog = load_readlog()["papers"]
            stars = load_stars()   # 읽을 논문(★): 논문마다 {t, list}, 응답 끝에 목록 이름도
            want_lines = "lines" in parse_qs(url.query)   # 휴대폰 화면: 목록의 제목 아래에 요약의 한 줄을 보인다 (파일 mtime 캐시 — 처음 한 번만 읽는다)
            for f in archive_pdfs():
                meta = parse_name(f)
                try:
                    meta["added"] = os.path.getmtime(os.path.join(ARCHIVE, f))
                except OSError:
                    meta["added"] = 0
                t = tags.get(f, {})
                if t.get("title"):  # 파일명은 80자로 잘리므로 전체 제목이 있으면 그걸 사용
                    meta["title"] = t["title"]
                meta.update({"file": f, "labels": t.get("labels", []),
                             "review": is_review_paper(meta.get("title") or "", t.get("labels", []) + t.get("suggested", [])),   # 목록 메타 줄에 '리뷰' 표시
                             "suggested": t.get("suggested", []),
                             "rejected": t.get("rejected", []),
                             "has_summary": os.path.exists(gen_path(f, "summary")),
                             "has_translation": os.path.exists(gen_path(f, "translation")),
                             "has_map": os.path.exists(gen_path(f, "map")),
                             "has_notes": os.path.exists(notes_path(f))})
                r = readlog.get(f)
                if r and r.get("last"):
                    meta["read"] = {"last": r["last"], "sec": r.get("sec", 0), "pos": r.get("pos", {}), "kind": r.get("kind", "summary")}
                s = stars["papers"].get(f)
                if isinstance(s, dict):
                    meta["star"] = {"t": s.get("t") or 0, "list": s.get("list") or ""}
                if meta["has_notes"]:
                    nd = load_notes(f)
                    meta["notes_n"] = len(nd.get("notes", [])) + len(nd.get("qa", []))
                if want_lines and meta["has_summary"]:
                    try:
                        meta["line"] = ms._paper_line(f)[:160]
                    except Exception:
                        pass
                jobs = {}
                for kind in ("summary", "translation", "map"):
                    j = _jobs.get((f, kind))
                    if j:
                        jobs[kind] = job_view(j)
                if jobs:
                    meta["jobs"] = jobs
                papers.append(meta)
            # classifying: 백그라운드 Claude 분류 진행 중 → 화면이 잠시 뒤 다시 받아 라벨을 채움
            with _lock:
                groups_now = load_json(LABELS_PATH, {})
                if not catalog_is_initial(groups_now) and label_meta(groups_now).get("분류기준편수") is None:
                    label_meta(groups_now)["분류기준편수"] = len(papers)   # 기준이 없던 기존 설치: 지금 편수를 기준으로 삼는다
                    save_json(LABELS_PATH, groups_now)
            self._send(200, {"papers": papers, "groups": groups_now, "classifying": classifying, "classifying_n": classifying_n,
                             "star_lists": stars["lists"],   # 읽을 논문의 목록 이름들 (차례대로) — 논문마다의 ★ 는 papers[].star
                             "version": app_version(),
                             "claude_problem": claude_error(),   # 로그인 만료·한도 등 최근 Claude 호출 문제 → 홈 안내
                             "claude": bool(engine_exe()), "engine": engine(), "ai_missing": engine_missing_msg(),   # 홈 화면이 엔진(Claude Code·Codex) 미설치 안내를 띄우는 데 씀
                             "catalog_nudge": catalog_nudge(groups_now, len(papers))})   # 체계 만들기 / 다시 분류 권유
        elif url.path == "/api/claude":
            p = engine_exe()
            self._send(200, {"found": bool(p), "path": p or "", "message": "" if p else engine_missing_msg(), "problem": claude_error(), "engine": engine()})
        elif url.path == "/view":
            with open(os.path.join(BASE, "reader.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/notes":
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            self._send(200, load_notes(name))
        elif url.path == "/api/captions":
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            if not os.path.isfile(os.path.join(ARCHIVE, name)):
                self._send(404, {"error": "no file"})
            else:
                try:
                    self._send(200, get_captions(name))
                except Exception as e:
                    self._send(200, {"captions": [], "error": str(e)[:200]})
        elif url.path == "/api/figs":
            # 논문의 그림·표 목록 — 휴대폰 화면이 번역 사이에 끼운다 (2026-11-07). 처음 여는 논문은 배경에서 자르며 building 을 준다
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            try:
                self._send(200, paper_figs(name))
            except Exception as e:
                self._send(200, {"figs": [], "building": False, "error": str(e)[:200]})
        elif url.path == "/figimg":
            # 잘라 둔 그림·표 PNG: ?file=<논문>&name=<fig3.png|tab1.png>
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0]); fname = os.path.basename(q.get("name", [""])[0])
            fp = os.path.join(fig_dir(name), fname) if fname.lower().endswith(".png") else ""
            if fp and os.path.isfile(fp):
                with open(fp, "rb") as f:
                    data = f.read()
                self.send_response(200); self.send_header("Content-Type", "image/png"); self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=86400"); self.end_headers(); self.wfile.write(data)
            else:
                self._send(404, {"error": "no fig"})
        elif url.path == "/api/eqindex":
            # 수식 색인(eqindex) — 읽기 창이 번역문의 [[EQ]] 그림을 전사로 그린다 (2026-10-30). {eqs, building}
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            try:
                ei = study._ei()
                d = ei.load(name) or {}
                eqs = [{k: e.get(k) for k in ("img", "n", "latex", "what", "vars", "partial", "key", "mml_ok", "page")} for e in (d.get("eqs") or []) if isinstance(e, dict)]
                building = name in _EQ_BUILDING
                if not building and eq_needs(name):      # 색인이 없으면(옛 판이면) 바로 만들기 시작한다 — 사용자(2026-11-07): '전사는 무조건'
                    building = eq_build_start(name)
                self._send(200, {"eqs": eqs, "ok": bool(d.get("ok")), "building": building, "backlog": dict(_EQ_BACKFILL)})
            except Exception as e:
                self._send(200, {"eqs": [], "building": name in _EQ_BUILDING, "error": str(e)[:200]})
        elif url.path == "/eq":
            # 수식 그림: ?file=<논문>&name=<pN_K.png>
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0]); fname = os.path.basename(q.get("name", [""])[0])
            fp = os.path.join(GEN_DIR, "수식", os.path.splitext(name)[0], fname)
            if os.path.isfile(fp):
                with open(fp, "rb") as f:
                    self._send(200, f.read(), "image/png")
            else:
                self._send(404, {"error": "no eq"})
        elif url.path == "/api/align":
            # 번역문의 [s번호] → 원문 문장·페이지 표 (없으면 {})
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            self._send(200, load_json(align_path(name), {}))
        elif url.path == "/api/stars":
            # 읽을 논문(★) 전부 — 목록 이름·편수 포함 (고치는 것은 POST /api/stars)
            self._send(200, stars_view())
        elif url.path == "/api/readlog":
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            self._send(200, load_readlog()["papers"].get(name, {}))
        elif url.path == "/api/reading_stats":
            # 날짜별 읽은 시간과 논문 목록 (MAENG_worklog 등 다른 앱이 가져다 쓰는 용도). ?days=7
            days = int(parse_qs(url.query).get("days", ["7"])[0])
            rl = load_readlog()
            with _lock:
                tags = load_json(TAGS_PATH, {})
            out = {}
            for d, v in sorted(rl.get("days", {}).items())[-days:]:
                items = sorted(v.get("papers", {}).items(), key=lambda kv: -kv[1])
                out[d] = {"sec": v.get("sec", 0),
                          "papers": [{"file": f, "sec": sc, "title": tags.get(f, {}).get("title") or parse_name(f)["title"]} for f, sc in items]}
            self._send(200, {"days": out, "total_papers_read": len(rl.get("papers", {}))})
        elif url.path == "/api/paperinfo":
            name = os.path.basename(parse_qs(url.query).get("file", [""])[0])
            with _lock:
                tags = load_json(TAGS_PATH, {})
            meta = parse_name(name)
            meta["title"] = tags.get(name, {}).get("title") or meta["title"]
            meta["file"] = name
            meta["has_summary"] = os.path.exists(gen_path(name, "summary"))
            meta["has_translation"] = os.path.exists(gen_path(name, "translation"))
            self._send(200, meta)
        elif url.path == "/pdf":
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0])
            path = os.path.join(ARCHIVE, name)
            if os.path.isfile(path) and name.lower().endswith(".pdf"):
                with open(path, "rb") as f:
                    self._send(200, f.read(), "application/pdf")
            else:
                self._send(404, {"error": "not found"})
        elif url.path == "/mapview":
            with open(os.path.join(BASE, "mapview.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/mapdata":
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0])
            p = gen_path(name, "map")
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    self._send(200, f.read(), "application/json; charset=utf-8")
            else:
                self._send(404, {"error": "not generated"})
        elif url.path == "/api/gentext":
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0])
            kind = q.get("kind", ["summary"])[0]
            p = gen_path(name, kind)
            if os.path.isfile(p):
                with open(p, encoding="utf-8") as f:
                    self._send(200, f.read().encode("utf-8"), "text/plain; charset=utf-8")
            else:
                self._send(404, {"error": "not generated"})
        elif url.path == "/api/genstatus":
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0])
            kind = q.get("kind", ["summary"])[0]
            if os.path.isfile(gen_path(name, kind)):
                self._send(200, {"status": "done"})
            else:
                job = _jobs.get((name, kind))
                if job is None:
                    self._send(200, {"status": "none"})
                else:
                    self._send(200, job_view(job))
        elif url.path == "/api/genpartial":
            # 생성 중인 요약/번역의 완성된 구간들 (읽기 화면 실시간 표시용)
            q = parse_qs(url.query)
            name = os.path.basename(q.get("file", [""])[0])
            kind = q.get("kind", ["summary"])[0]
            job = _jobs.get((name, kind))
            if os.path.isfile(gen_path(name, kind)):
                self._send(200, {"status": "done"})
            elif not job:
                self._send(200, {"status": "none"})
            else:
                v = job_view(job)
                v["total"] = job.get("total", 0)
                v["parts"] = {str(i): t for i, t in enumerate(job.get("partial") or []) if t}
                self._send(200, v)
        elif url.path == "/api/queue_status":
            # 배치(batch_generate.py) 진행 상황: 가장 최근 대기열 파일 + 야간작업_기록.txt 의 마지막 회차 기록으로 완료/실패/남은 것 계산
            import glob as _glob
            qfiles = sorted(_glob.glob(os.path.join(GEN_DIR, "*대기열*.json")), key=os.path.getmtime)
            out = {"active": False}
            if qfiles:
                qp = qfiles[-1]
                q = load_json(qp, {})
                logp = os.path.join(GEN_DIR, "야간작업_기록.txt")
                lines = []
                if os.path.isfile(logp):
                    with open(logp, encoding="utf-8") as f:
                        lines = f.read().split("\n")
                starts = [i for i, l in enumerate(lines) if "야간 일괄 생성 시작" in l]
                idx = starts[-1] if starts else 0
                seg = lines[idx:]
                finished = any("야간 일괄 생성 끝" in l for l in seg)
                labels = {"summary": "요약", "translation": "번역", "map": "관련맵"}
                kinds = {}
                for k, lab in labels.items():
                    items = q.get(k, [])
                    if not items:
                        continue
                    done, failed = [], []
                    for name in items:
                        key = name[:60]
                        st = None
                        for l in seg:
                            if ("[" + lab + "] ") in l and key in l:
                                if "완료" in l or "이미 있음" in l:
                                    st = "done"
                                elif "실패" in l or "포기" in l or "초과" in l:
                                    st = "failed"
                        if st == "done":
                            done.append(name)
                        elif st == "failed":
                            failed.append(name)
                    kinds[k] = {"total": len(items), "done": len(done), "failed": failed,
                                "pending": [n for n in items if n not in done and n not in failed]}
                out = {"active": not finished, "queue": os.path.basename(qp), "started": lines[idx][:14] if idx < len(lines) else "",
                       "kinds": kinds, "force": q.get("force", [])}
            self._send(200, out)
        elif url.path == "/api/jobs":
            # 진행 중/실패한 모든 작업 (재시작 전 확인용)
            out = [{"file": k[0], "kind": k[1], **job_view(j)} for k, j in list(_jobs.items())]
            self._send(200, {"jobs": out, "running": sum(1 for j in out if j["status"] == "running")})
        elif url.path == "/explore":
            with open(os.path.join(BASE, "explore.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/figure":   # 그림 만들기 — 글을 바탕으로 구도·그림체를 골라 도식을 그리고 PPT 로 받는 창 (paper-search\figure.html, 2026-11-19). API 는 원고 모듈(/api/ms/figure/*)
            with open(os.path.join(BASE, "figure.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/wanted":   # 받을 논문 — 서재에 없는 논문을 찾아 받는 페이지 (paper-search\wanted.html, 2026-11-04)
            with open(os.path.join(BASE, "wanted.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/wanted":   # 담아 둔 받을 논문 (연구노트\_받을논문.json — 연구 노트의 큰 물음과 같은 대기열); ?sync=1 은 서재에 들어왔는지 다시 봄
            self._send(200, {"items": notes.wanted_list(sync=parse_qs(url.query).get("sync", [""])[0] == "1"), "fetch_dir": FETCH_DIR, "caps": fetch_caps(), "open": wopen_view()})
        elif url.path == "/start":   # 처음 설정 — Claude Code · 수집 폴더 · 라벨 체계 · 학습 같은 처음 할 일을 한눈에 (paper-search\start.html). 사용법의 「시작하기」 가 처음 한 번 보내고, ⚙ 일반에서 다시 연다
            with open(os.path.join(BASE, "start.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path == "/api/start":
            self._send(200, start_view())
        elif url.path == "/api/update_check":   # GitHub Releases 의 새 판 (하루 캐시, 실패는 조용히)
            self._send(200, update_check("force" in parse_qs(url.query)))
        elif url.path == "/tutorial":   # 사용법 — 화면마다 그림에 말풍선으로 (paper-search\tutorial.html, 그림은 tutorial\)
            with open(os.path.join(BASE, "tutorial.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif url.path.startswith("/tutorial/"):
            fname = os.path.basename(url.path)
            fpath = os.path.join(BASE, "tutorial", fname)
            ext = fname.rsplit(".", 1)[-1].lower()
            ctypes = {"png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml"}
            if ext in ctypes and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctypes[ext])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not found"})
        elif url.path == "/favicon.ico" or url.path.startswith("/logo/"):
            # 로고·아이콘 파일 (paper-search\logo\, make_logo.py 로 생성)
            fname = "athenaeum.ico" if url.path == "/favicon.ico" else os.path.basename(url.path)
            fpath = os.path.join(BASE, "logo", fname)
            ctypes = {"svg": "image/svg+xml", "png": "image/png", "ico": "image/x-icon"}
            ext = fname.rsplit(".", 1)[-1].lower()
            if ext in ctypes and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctypes[ext])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "not found"})
        elif url.path == "/ui.css":
            with open(os.path.join(BASE, "ui.css"), "rb") as f:
                self._send(200, f.read(), "text/css; charset=utf-8")
        elif url.path == "/api/fonts":   # 사용자가 추가한 글꼴 (저장소 옆 '글꼴' 폴더)
            self._send(200, {"fonts": user_fonts()})
        elif url.path.startswith("/userfont/"):
            fname = os.path.basename(unquote(url.path))
            fpath = os.path.join(FONT_DIR, fname)
            ext = fname.rsplit(".", 1)[-1].lower()
            if ext in _FONT_TYPES and os.path.isfile(fpath):
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", _FONT_TYPES[ext])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, {"error": "no font"})
        elif url.path == "/api/version":   # 실행 bat(launch_check)·설치 도우미·환경설정이 어느 판이 도는지 확인
            self._send(200, {"version": app_version(), "ui": ui_stamp(), "engine": engine(), "remote": bool(getattr(self, "_remote", False))})   # ui = 화면 파일이 마지막으로 바뀐 때 · engine = 화면이 모델 이름표를 맞추는 데 — 열어 둔 창이 옛 화면인지 ui.js 가 견준다
        elif url.path == "/ui.js":
            with open(os.path.join(BASE, "ui.js"), "rb") as f:
                self._send(200, f.read(), "application/javascript; charset=utf-8")
        elif url.path == "/map.js":
            with open(os.path.join(BASE, "map.js"), "rb") as f:
                self._send(200, f.read(), "application/javascript; charset=utf-8")
        elif url.path.startswith("/fonts/"):
            # 로컬 글꼴 파일 (Pretendard 등) — 인터넷 없이도 뜨게 paper-search\fonts\ 에서 제공
            fname = os.path.basename(url.path)
            fpath = os.path.join(BASE, "fonts", fname)
            if fname.lower().endswith((".woff2", ".woff", ".ttf")) and os.path.isfile(fpath):
                ctype = {"woff2": "font/woff2", "woff": "font/woff", "ttf": "font/ttf"}[fname.rsplit(".", 1)[1].lower()]
                with open(fpath, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=31536000")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404); self.end_headers()
        elif url.path == "/api/explore":
            # 주제 키워드로 OpenAlex 전체 검색 (탐색)
            import mapper
            q = parse_qs(url.query)
            query = q.get("q", [""])[0].strip()
            year = q.get("year", [""])[0]
            sort = q.get("sort", ["relevance"])[0]
            if not query:
                self._send(400, {"error": "검색어가 없습니다"})
                return
            # 제목+초록에 모든 단어가 들어간 논문만 (본문 어딘가 스치는 논문 제외).
            # 사용자가 AND/OR/NOT/따옴표를 쓰면 그대로, 아니면 단어들을 AND로 묶음
            q_clean = query.replace(",", " ")
            if re.search(r"\b(AND|OR|NOT)\b|\"", q_clean):
                q_filter = q_clean
            else:
                q_filter = " AND ".join(q_clean.split())
            filters = ["title_and_abstract.search:" + q_filter]
            if year.isdigit():
                filters.append("publication_year:>" + str(int(year) - 1))
            params = {"search": query, "filter": ",".join(filters), "per-page": "50",
                      "select": mapper.SELECT + ",abstract_inverted_index,relevance_score"}
            if sort == "cited":
                params["sort"] = "cited_by_count:desc"
            elif sort == "recent":
                params["sort"] = "publication_year:desc"
            relaxed = False
            m_doi = re.search(r"\b(10\.\d{4,9}/[^\s\"'<>]+)", query)
            try:
                if m_doi:   # DOI 를 적으면(주소째 붙여 넣어도) 그 논문 하나 — 아는 논문을 폰에서 바로 찾아 받으려고 (2026-11-11)
                    doi_q = m_doi.group(1).rstrip(".,;)")
                    d = {"results": [mapper._get(mapper.API + "/works/doi:" + doi_q, {"select": mapper.SELECT + ",abstract_inverted_index"})], "meta": {"count": 1}}
                    q_filter = ""
                else:
                    d = mapper._get(mapper.API + "/works", params)
                # 단어를 전부 AND 로 묶어 5편도 안 나오면, OpenAlex 자체 관련도 검색(search 만)으로 느슨하게 다시 찾는다
                if not m_doi and (d.get("meta", {}).get("count", 0) or 0) < 5 and len(q_clean.split()) > 2 and not re.search(r"\b(AND|OR|NOT)\b|\"", q_clean):
                    loose = dict(params); loose["filter"] = ",".join(filters[1:]) if len(filters) > 1 else ""
                    if not loose["filter"]:
                        loose.pop("filter")
                    d = mapper._get(mapper.API + "/works", loose); relaxed = True
            except Exception as e:
                self._send(200, {"error": ("이 DOI 의 논문을 찾지 못했습니다. DOI 를 다시 확인해 주세요." if "404" in str(e) else "DOI 로 찾지 못했습니다 — " + str(e)[:120]) if m_doi else str(e)[:200], "results": []})
                return
            with _lock:
                tags = load_json(TAGS_PATH, {})
            owned_idx = archive_title_index(tags)
            pref_norm = [_jnorm(x) for x in preferred_journals()]
            # OpenAlex는 어간 처리 때문에 machining≈machine 으로 매칭함.
            # 입력한 단어가 그 형태 그대로(복수/과거형 정도만 허용) 제목·초록에 있는 결과를 위로 올린다.
            words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z\-]{2,}", q_filter)
                     if w.upper() not in ("AND", "OR", "NOT")]
            def strict_hits(text):
                hits = 0
                for w in words:
                    forms = {w, w + "s", w + "es"}
                    if w.endswith("ing"):
                        forms |= {w[:-3] + "ed", w[:-3] + "e"}  # machining -> machined, (machine 제외는 아래서)
                        forms.discard(w[:-3] + "e")
                    if any(re.search(r"\b" + re.escape(f) + r"\b", text) for f in forms):
                        hits += 1
                return hits
            results = []
            for it in d.get("results", []):
                n = mapper._node(it, set(), 0,
                                 owned_idx.get(mapper.norm_title(it.get("display_name"))))
                n.pop("_refs", None)
                inv = it.get("abstract_inverted_index") or {}
                ws = sorted((p, w) for w, ps in inv.items() for p in ps)
                abstract = " ".join(w for _, w in ws)
                n["abstract"] = abstract[:2500]
                n["strict"] = strict_hits((n["title"] + " " + abstract).lower())
                n["rel"] = it.get("relevance_score") or 0
                n["abbr"] = journal_abbr(n.get("venue"))      # 스마트 결과와 같은 표시(저널 약어 · ★ 우선 저널) — 폰 화면의 줄이 쓴다
                n["top"] = is_pref_venue(n.get("venue"), pref_norm)
                results.append(n)
            # 정확 일치 단어 수 우선, 그 안에서 선택한 정렬 기준
            keyf = {"cited": lambda x: (x["strict"], x["cit"]),
                    "recent": lambda x: (x["strict"], x["year"]),
                    }.get(sort, lambda x: (x["strict"], x["rel"]))
            results.sort(key=keyf, reverse=True)
            self._send(200, {"relaxed": relaxed, "results": results, "total": d.get("meta", {}).get("count", 0),
                             "words": words, "doi": bool(m_doi)})
        elif url.path == "/api/smart_history":   # 탐색 기록: 목록 · ?id= 로 하나 열기 · ?id=&delete=1
            qs = parse_qs(url.query)
            hid = qs.get("id", [""])[0]
            if hid and qs.get("delete", [""])[0] == "1":
                self._send(200, {"ok": smart_history_delete(hid), "items": _hist_index().get("items") or []})
            elif hid:
                d = smart_history_get(hid)
                if d and qs.get("lite", [""])[0] == "1":   # 폰 화면: 맵을 뺀 것
                    d = {"meta": d.get("meta") or {}, "result": _smart_lite(d.get("result"))}
                self._send(200 if d else 404, d or {"error": "그 기록이 없습니다"})
            else:
                self._send(200, {"items": _hist_index().get("items") or [], "caps": fetch_caps()})
        elif url.path == "/api/lab_recent":   # 연구 그룹의 최신 논문 (탐색의 「연구 그룹」 줄)
            aid = re.sub(r"[^A-Za-z0-9]", "", parse_qs(url.query).get("author", [""])[0])
            if not aid:
                self._send(400, {"error": "저자 id 가 없습니다"})
                return
            try:
                self._send(200, {"items": lab_recent(aid)})
            except Exception as e:
                self._send(200, {"error": str(e)[:300], "items": []})
        elif url.path == "/api/libnet":   # 서재 인용 이웃 색인의 상태 · ?build=1 이면 (다시) 만들기 · ?gaps=1 이면 서재가 가장 많이 인용하는데 없는 논문
            qs = parse_qs(url.query)
            if qs.get("build", [""])[0] == "1" and not _libnet["building"]:
                threading.Thread(target=libnet_build, daemon=True).start()
            net = libnet_load()
            papers = net.get("papers") or {}
            out = {"indexed": sum(1 for r in papers.values() if r.get("id")), "known": len(papers), "building": _libnet["building"], "done": _libnet["done"], "total": _libnet["total"], "err": _libnet["err"], "t": net.get("t")}
            if qs.get("gaps", [""])[0] == "1":
                out["gaps"] = libnet_gaps(int(qs.get("n", ["30"])[0] or 30))
            self._send(200, out)
        elif url.path == "/api/smart_status":
            qs = parse_qs(url.query)
            k = qs.get("key", [""])[0]
            job = _jobs.get((k, "smart"))
            if not job:
                self._send(200, {"status": "none"})
            elif job["status"] == "done" and qs.get("brief", [""])[0] == "1":   # 끝났는지만 (폰의 탐색 탭이 '찾는 중' 표시를 거둘 때)
                self._send(200, {"status": "done", "hid": job.get("hid") or ""})
            elif job["status"] == "done":
                self._send(200, {"status": "done", "result": _smart_lite(job["result"]) if qs.get("lite", [""])[0] == "1" else job["result"], "hid": job.get("hid") or ""})
            else:
                v = job_view(job); v["error"] = job.get("error", "")
                self._send(200, v)
        elif url.path == "/api/openalex_status":
            # 맵 서비스(OpenAlex) 상태 확인: 재시도 없이 가볍게 한 번씩만
            import requests as rq
            result = {}
            probes = {
                "lookup": ("https://api.openalex.org/works/W2741809807", {}),
                "search": ("https://api.openalex.org/works", {"search": "tantalum cutting", "per-page": "1"}),
            }
            import mapper
            key = mapper.api_key()
            for name, (u, p) in probes.items():
                try:
                    p = dict(p, mailto="maenglaboratory@gmail.com")
                    if key:
                        p["api_key"] = key
                    r = rq.get(u, params=p, timeout=12)
                    result[name] = r.status_code
                    if r.status_code == 429 and "budget" in r.text.lower():
                        result["budget"] = True      # 일일 한도 소진 (키 없으면 네트워크 공용 한도)
                except Exception:
                    result[name] = 0
            result["ok"] = result.get("lookup") == 200 and result.get("search") == 200
            result["key"] = bool(key)
            self._send(200, result)
        elif url.path == "/api/settings":
            # 서버 쪽 설정 (API 키 · 우선 저널 · 전용 Claude 계정). 키 값은 돌려주지 않고 끝 4자만
            self._send(200, settings_view())
        elif url.path == "/api/archive_stamp":   # 서재가 바뀌었나(편수 · 가장 새 파일의 시각) — 탐색 창이 보유 표시를 바로 맞추는 데 쓴다 (사용자 2026-10-08)
            files = archive_pdfs()
            try:
                t = max((os.path.getmtime(os.path.join(ARCHIVE, f)) for f in files), default=0)
            except OSError:
                t = 0
            self._send(200, {"n": len(files), "t": int(t)})
        elif url.path == "/api/fulltext":   # 홈 검색 Enter: PDF 본문까지. 낱말 단위로 모든 낱말이 든 논문만 ('ti' 가 cutting 에 걸리지 않게)
            q = parse_qs(url.query).get("q", [""])[0].lower().strip()
            texts = _texts_cache or load_json(TEXTS_PATH, {})
            words = [w for w in re.split(r"\s+", q) if len(w) >= 2][:8]
            hits = []
            if words:
                rxs = [re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", re.I) for w in words]
                hits = [f for f, t in texts.items() if all(rx.search(t) for rx in rxs)]
            n = len(texts)
            too_common = bool(n >= 10 and len(hits) > n * 0.6)   # 대부분 논문에 있는 말이면 본문 검색은 뜻이 없다 → 건너뛰고 알림
            self._send(200, {"files": [] if too_common else hits, "hits": len(hits), "indexed": n, "too_common": too_common, "words": words})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            return self._do_post()
        except PermissionError as e:
            if getattr(self, "_remote", False) and str(e) == _LOCAL_ONLY_MSG:      # 다른 기기에서 이 PC 의 폴더·파일을 열려고 한 요청 (막아 둔 os.startfile)
                return self._send(403, {"error": _LOCAL_ONLY_MSG})
            raise

    def _do_post(self):
        if not self._gate("POST"):
            return
        if urlparse(self.path).path == "/api/upload":
            return self._upload()
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            return self._send(400, {"error": "bad length"})
        if self._preauth and length > 4096:      # 로그인 전의 요청이 큰 본문을 읽히지 못하게 (주소에 ?x 를 붙여도)
            self.close_connection = True
            return self._send(413, {"error": "요청이 너무 큽니다"})
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except ValueError:
            self._send(400, {"error": "bad json"})
            return
        if not isinstance(body, dict):
            body = {}
        if self.path in ("/api/login", "/api/logout", "/api/remote", "/api/backup"):
            return self._remote_post(body)
        if self._remote and self.path == "/api/intake" and body.get("op") in ("open_log", "open_watch", "open_config", "config"):
            return self._send(403, {"error": _LOCAL_ONLY_MSG})
        if self.path.startswith("/api/ms"):
            return ms.handle_post(self, body)
        if self.path.startswith("/api/vocab"):
            return vocab.handle_post(self, body)
        if self.path.startswith("/api/study"):
            return study.handle_post(self, body)
        if self.path.startswith("/api/learn"):
            return corpus.handle_post(self, body)
        if self.path == "/api/shelf":
            return shelf.handle_post(self, body)
        if self.path == "/api/fieldmap":
            return fieldmap.handle_post(self, body)   # 분야 지도 만들기 (2026-11-26)
        if self.path == "/api/autotr":
            return autotr.handle_post(self, body)   # 자동 번역: settings · queue_missing · run_now · clear_fails
        if self.path.startswith("/api/notes/") or (self.path == "/api/notes" and not body.get("file")):
            return notes.handle_post(self, body)   # 읽기 화면의 논문 메모(POST /api/notes {file, op}) 는 아래 옛 라우트로
        if self.path == "/api/intake":
            return self._send(200, intake.control(body))
        if self.path == "/api/stars":
            # 읽을 논문(★) 담기·빼기·목록 고치기 — 홈·읽기 창·휴대폰 화면 공통 (다른 기기에서도 된다)
            return self._send(200, stars_op(body))
        if self.path == "/api/read_ping":
            # 읽기 화면의 30초 신호 {file, kind, pos(0~1), sec}
            name = os.path.basename(body.get("file", ""))
            if name and os.path.isfile(os.path.join(ARCHIVE, name)):
                record_reading(name, body.get("kind") or "summary", body.get("pos"), body.get("sec") or 0)
            self._send(200, {"ok": True})
            return
        if self.path == "/api/notes":
            name = os.path.basename(body.get("file", ""))
            data = load_notes(name)
            op = body.get("op")
            if op == "add_note":
                data["notes"].insert(0, {"t": time.strftime("%Y-%m-%d %H:%M"), "quote": body.get("quote", "")[:1000],
                                         "text": body.get("text", "")[:5000], "kind": body.get("kind", "")})
            elif op == "del_note":
                idx = body.get("idx")
                if isinstance(idx, int) and 0 <= idx < len(data["notes"]):
                    data["notes"].pop(idx)
            elif op == "del_qa":
                qid = body.get("id")
                if qid:  # 해당 질문과 그 아래 답글 전부
                    doomed = {qid}
                    changed = True
                    while changed:
                        changed = False
                        for x in data["qa"]:
                            if x.get("parent") in doomed and x["id"] not in doomed:
                                doomed.add(x["id"]); changed = True
                    data["qa"] = [x for x in data["qa"] if x["id"] not in doomed]
                else:
                    idx = body.get("idx")
                    if isinstance(idx, int) and 0 <= idx < len(data["qa"]):
                        data["qa"].pop(idx)
            save_notes(name, data)
            self._send(200, data)
        elif self.path == "/api/ask":
            name = os.path.basename(body.get("file", ""))
            question = (body.get("question") or "").strip()
            quote_txt = (body.get("quote") or "").strip()
            if not question or not os.path.isfile(os.path.join(ARCHIVE, name)):
                self._send(400, {"error": "질문이 없습니다"})
                return
            data = load_notes(name)
            parent = (body.get("parent") or "").strip()
            history = []
            if parent:  # 답글: 부모와 그 조상들의 문답을 맥락으로
                byid = {x["id"]: x for x in data["qa"]}
                cur = byid.get(parent)
                chain = []
                while cur and len(chain) < 6:
                    chain.append((cur.get("q", ""), cur.get("a", "")))
                    cur = byid.get(cur.get("parent") or "")
                history = chain[::-1]
                if parent in byid and not quote_txt:
                    quote_txt = byid[parent].get("quote", "")
            answer = answer_question(name, quote_txt, question, history)
            if not answer:
                self._send(200, {"error": "Claude 응답 실패 (로그인/사용량 확인)"})
                return
            data = load_notes(name)
            item = {"id": "q" + str(int(time.time() * 1000)), "t": time.strftime("%Y-%m-%d %H:%M"), "quote": quote_txt[:1000],
                    "q": question[:2000], "a": answer[:20000], "kind": body.get("kind", "")}
            if parent:
                item["parent"] = parent
            data["qa"].insert(0, item)
            save_notes(name, data)
            self._send(200, {"answer": answer, "qa": data["qa"]})
        elif self.path == "/api/locate":
            name = os.path.basename(body.get("file", ""))
            passage = (body.get("passage") or "").strip()
            if not passage or not os.path.isfile(os.path.join(ARCHIVE, name)):
                self._send(400, {"error": "구절이 없습니다"})
                return
            res = locate_in_pdf(name, passage)
            self._send(200, res or {"error": "원문 위치를 찾지 못했습니다"})
        elif self.path == "/api/eqindex":         # 수식 색인 만들기(Sonnet, 배경) — 읽기 창의 「전사 만들기」 (2026-10-30)
            name = os.path.basename(str(body.get("file") or ""))
            if not name:
                self._send(400, {"error": "file"})
                return
            self._send(200, {"ok": True, "building": eq_build_start(name)})
        elif self.path == "/api/claude_cancel":   # 대화의 「취소」 — 돌고 있는 claude 호출을 이름으로 끊는다 (원고·탐색은 화면이 물음마다 이름을 붙여 보낸다)
            self._send(200, {"ok": claude_cancel(str(body.get("job") or ""))})
        elif self.path == "/api/explore_chat":
            # 탐색 화면의 Claude 대화: 지금 화면의 검색 결과(번호 매긴 목록)를 맥락으로 질문에 답한다 (Opus)
            question = (body.get("question") or "").strip()
            if not question:
                self._send(400, {"error": "질문이 없습니다"})
                return
            items = body.get("items") or []
            listing = "\n".join("[%s] (%s) %s%s — %s%s%s" % (
                it.get("n"), it.get("year") or "?", (it.get("title") or "")[:140], (" (리뷰)" if it.get("review") else "") + (" ★보유" if it.get("owned") else ""),
                (it.get("author") or "?"), (" · " + it["venue"]) if it.get("venue") else "", (" · 피인용 %s" % it["cit"]) if it.get("cit") is not None else "")
                + ((" :: " + (it.get("abstract") or "")[:280]) if it.get("abstract") else "") for it in items[:80])
            hist = "\n".join("[%s] %s" % ("나" if m.get("role") == "user" else "Claude", (m.get("text") or "")[:1500]) for m in (body.get("history") or [])[-8:])
            prompt = ("당신은 기계가공·재료 분야 문헌 조사를 함께하는 공저자다. 사용자가 논문 검색 화면에서 아래 결과를 보며 묻는다.\n"
                      "규칙: 한국어로, 군말 없이 구체적으로. 논문을 언급할 때는 반드시 목록 번호를 [12] 처럼 붙여라 (화면에서 그 논문으로 이동한다). "
                      "목록에 없는 논문을 아는 척하지 마라 (있으면 '목록 밖'이라고 밝히고 제목·저자·연도만). "
                      "★보유 는 사용자가 이미 PDF 를 가진 논문이다. 검색어를 제안할 때는 '검색어:' 로 시작하는 줄에 영어 2~4 단어 조합으로 써라.\n\n"
                      "[검색어] %s\n[조사 의도] %s\n\n[화면의 논문 목록: 번호 (연도) 제목 — 저자 · 저널 · 피인용 :: 초록]\n%s\n\n%s[질문]\n%s"
                      % (body.get("q") or "", body.get("intent") or "(스마트 탐색 없음)", listing or "(결과 없음)",
                         ("[지금까지의 대화]\n" + hist + "\n\n") if hist else "", question))
            rid = str(body.get("rid") or "")
            res = claude_run(prompt, timeout=300, model="opus", job=("explore:" + rid) if rid else None)   # rid = 화면이 물음마다 붙인 이름 — 「취소」 용
            if (res or {}).get("cancelled"):
                self._send(200, {"cancelled": True})
                return
            answer = ((res or {}).get("text") or "").strip()
            if not answer:
                self._send(200, {"error": "Claude 응답이 없습니다" + ((" — " + claude_error()) if claude_error() else "")})
                return
            self._send(200, {"answer": answer})
        elif self.path == "/api/fonts":   # 글꼴 파일 올리기 {name, b64}
            import base64
            name = re.sub(r'[\\/:*?"<>|]+', " ", os.path.basename(str(body.get("name") or ""))).strip()
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in _FONT_TYPES:
                return self._send(400, {"error": "글꼴 파일(.ttf · .otf · .woff · .woff2)만 넣을 수 있습니다"})
            try:
                raw = base64.b64decode(body.get("b64") or "")
            except Exception:
                raw = b""
            if not raw or len(raw) > 40 * 1024 * 1024:
                return self._send(400, {"error": "파일이 비었거나 너무 큽니다 (40MB 이하)"})
            os.makedirs(FONT_DIR, exist_ok=True)
            with open(os.path.join(FONT_DIR, name), "wb") as f:
                f.write(raw)
            self._send(200, {"ok": True, "fonts": user_fonts(), "added": os.path.splitext(name)[0]})
        elif self.path == "/api/claude_install":   # 「처음 설정」·⚙ 에서: 설치 명령을 PowerShell 창에 연다 (설치 도우미와 같은 한 줄). {engine: codex} 면 Codex CLI(winget)
            eng = body.get("engine") or engine()
            cmd = (CODEX_INSTALL_CMD + "; Write-Host ''; Write-Host 'Codex CLI installed. Close this window, then use the Login button (codex login).'") if eng == "codex" else "irm https://claude.ai/install.ps1 | iex"
            try:
                subprocess.Popen(["powershell", "-NoExit", "-ExecutionPolicy", "Bypass", "-Command", cmd], creationflags=0x10 | 0x200)
            except Exception as e:
                return self._send(200, {"error": "창을 열지 못했습니다: " + str(e)[:200]})
            self._send(200, {"ok": True})
        elif self.path == "/api/claude_login" and (body.get("engine") or engine()) == "codex":   # Codex: 보이는 콘솔 창에 codex login — 브라우저가 열려 ChatGPT 계정으로 로그인. 전용 폴더가 있으면 CODEX_HOME
            use_default = bool(body.get("default"))
            d = "" if use_default else codex_home()
            exe = find_codex()
            if not exe:
                return self._send(200, {"error": CODEX_MISSING_MSG})
            try:
                env = dict(os.environ)
                if d:
                    os.makedirs(d, exist_ok=True)
                    env["CODEX_HOME"] = d
                    line = ("title Athenaeum Codex login && echo [Athenaeum] This window uses the Athenaeum-only ChatGPT account folder: && echo    %s && "
                            "echo A browser opens - sign in with the OTHER ChatGPT account. When it says logged in, close this window. && echo. && \"%s\" login") % (d, exe)
                else:
                    line = ("title Athenaeum Codex login && echo [Athenaeum] Signing in to Codex with your ChatGPT account: a browser opens, approve there. "
                            "When this window says logged in, close it. && echo. && \"%s\" login") % exe
                subprocess.Popen("cmd /k " + line, env=env, cwd=claude_cwd(), creationflags=0x10 | 0x200)
                _CODEX_LOGIN.update(ok=None)   # 다음 확인은 새로
            except Exception as e:
                return self._send(200, {"error": "창을 열지 못했습니다: " + str(e)[:200]})
            self._send(200, {"ok": True, "dir": d})
        elif self.path == "/api/claude_login":   # 전용 계정 폴더로 claude 를 보이는 콘솔 창에 연다 — 사용자가 그 창에서 /login (한 번). {default: true} 면 이 PC 의 기본 로그인(「처음 설정」 이 쓴다)
            use_default = bool(body.get("default"))
            d = "" if use_default else claude_config_dir()
            exe = find_claude()
            if not d and not use_default:
                return self._send(200, {"error": "먼저 「Athenaeum 전용 Claude 계정」 을 켜세요"})
            if not exe:
                return self._send(200, {"error": CLAUDE_MISSING_MSG})
            try:
                env = dict(os.environ)
                # 내용은 ASCII 로 (cmd 창은 시스템 코드페이지). 전용 폴더는 비어 있어 claude 가 첫 설정(테마 → 로그인)부터 묻는다
                if d:
                    os.makedirs(d, exist_ok=True)
                    env["CLAUDE_CONFIG_DIR"] = d
                    line = ("title Athenaeum Claude login && echo [Athenaeum] This window uses the Athenaeum-only Claude account folder: && echo    %s && "
                            "echo Sign in here with the OTHER account (type /login if it does not ask). When done, type /exit and close this window. && echo. && \"%s\"") % (d, exe)
                else:
                    line = ("title Athenaeum Claude login && echo [Athenaeum] Sign in to Claude Code here: type /login if it does not ask, approve in the browser. "
                            "When done, type /exit and close this window. && echo. && \"%s\"") % exe
                subprocess.Popen("cmd /k " + line, env=env, cwd=claude_cwd(), creationflags=0x10 | 0x200)   # CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP — 서버가 꺼져도 창은 남는다
            except Exception as e:
                return self._send(200, {"error": "창을 열지 못했습니다: " + str(e)[:200]})
            self._send(200, {"ok": True, "dir": d})
        elif self.path == "/api/wanted":   # 받을 논문: add(담기) · del · sync · oa(열린 접근 주소) · fetch(받아서 보관소에) (2026-11-04) · open(담아 둔 논문의 출판사 링크를 이 PC 의 브라우저에 모두 열기 — 이 PC 에서만, 2026-11-11)
            op = body.get("op")
            if op == "add":
                self._send(200, {"items": notes.wanted_put(body.get("items") or [], body.get("src") or {})})
            elif op == "del":
                self._send(200, notes.wanted_del(str(body.get("key") or ""), mine_only=bool(body.get("mine"))))
            elif op == "sync":
                self._send(200, {"items": notes.wanted_list(sync=True)})
            elif op == "oa":
                self._send(200, {"oa": oa_lookup(body.get("items") or [])})
            elif op == "fetch":
                self._send(200, wanted_fetch(body))
            elif op in ("open", "open_stop"):      # 링크 모두 열기 — 이 PC 의 브라우저에 탭을 여는 일이라 이 PC 에서만
                if self._remote:
                    return self._send(403, {"error": _LOCAL_ONLY_MSG})
                if op == "open_stop":
                    _WOPEN["stop"] = True
                    return self._send(200, wopen_view())
                self._send(200, wanted_open(body))
            else:
                self._send(400, {"error": "bad op"})
        elif self.path == "/api/owned_check":   # 탐색 결과의 논문들이 지금 서재에 있나 → {id: 파일} (owned_map — 연구 노트의 공백 검증도 같은 함수를 쓴다, 2026-10-26)
            self._send(200, {"owned": owned_map(body.get("items") or [])})
        elif self.path == "/api/settings":
            import mapper
            d = mapper.settings()
            if "openalex_api_key" in body:
                k = str(body.get("openalex_api_key") or "").strip()
                if k:
                    d["openalex_api_key"] = k
                else:
                    d.pop("openalex_api_key", None)
                mapper.save_settings(d)
                mapper._breaker.update(fails=0, until=0)   # 키를 바꿨으면 차단 해제하고 다시 시도
            if "elsevier_api_key" in body:   # 탐색 맵의 초록 찾기용 (Elsevier 논문은 OpenAlex 에 초록이 없음)
                ek = str(body.get("elsevier_api_key") or "").strip()
                if ek:
                    d["elsevier_api_key"] = ek
                else:
                    d.pop("elsevier_api_key", None)
                mapper.save_settings(d)
            if "claude_own_account" in body:   # Athenaeum 만 따로 다른 Claude 계정으로(CLAUDE_CONFIG_DIR). 켜면 ~/.claude-athenaeum(또는 적어 준 폴더), 끄면 기본 로그인
                if body.get("claude_own_account"):
                    d["claude_config_dir"] = str(body.get("claude_config_dir") or d.get("claude_config_dir") or CLAUDE_OWN_DIR).strip()
                    try:
                        os.makedirs(d["claude_config_dir"], exist_ok=True)
                    except OSError:
                        pass
                else:
                    d.pop("claude_config_dir", None)
                mapper.save_settings(d)
                CLAUDE_STATE.update(err="", t=0)   # 계정을 바꿨으니 옛 로그인 오류 알림은 지운다
            if "engine" in body:   # 쓰는 AI: claude | codex (2026-11-02). 바꾸면 옛 오류 알림과 로그인 확인 캐시를 지운다
                e = str(body.get("engine") or "claude").strip().lower()
                if e in ENGINES:
                    if e == "claude":
                        d.pop("engine", None)
                    else:
                        d["engine"] = e
                    mapper.save_settings(d)
                    CLAUDE_STATE.update(err="", t=0)
                    _CODEX_LOGIN.update(ok=None)
            for k in ("codex_model", "codex_model_fast", "codex_path"):   # GPT 모델 이름 둘(큰 모델·가벼운 모델) · codex 실행 파일 경로(비우면 알아서 찾음)
                if k in body:
                    v = str(body.get(k) or "").strip()
                    if v:
                        d[k] = v
                    else:
                        d.pop(k, None)
                    mapper.save_settings(d)
                    _CODEX_EFFORT_CAP.clear()
            if "codex_own_account" in body:   # Athenaeum 만 따로 다른 ChatGPT 계정으로(CODEX_HOME). 켜면 ~/.codex-athenaeum, 끄면 기본 로그인
                if body.get("codex_own_account"):
                    d["codex_home"] = str(body.get("codex_home") or d.get("codex_home") or CODEX_OWN_DIR).strip()
                    try:
                        os.makedirs(d["codex_home"], exist_ok=True)
                    except OSError:
                        pass
                else:
                    d.pop("codex_home", None)
                mapper.save_settings(d)
                CLAUDE_STATE.update(err="", t=0)
                _CODEX_LOGIN.update(ok=None)
            if body.get("codex_recheck"):   # 「다시 확인」 — 로그인 상태를 새로 묻는다
                _CODEX_LOGIN.update(ok=None)
            if "preferred_journals" in body:   # 탐색의 우선 저널 — 줄·쉼표로 나눈 이름들. 비우면 기본 다섯으로
                names = [x.strip() for x in re.split(r"[\n,;]+", str(body.get("preferred_journals") or "")) if x.strip()]
                if names:
                    d["preferred_journals"] = names[:12]
                else:
                    d.pop("preferred_journals", None)
                mapper.save_settings(d)
            self._send(200, dict(settings_view(), ok=True))
        elif self.path == "/api/smart_brief":   # 탐색 맵의 정보 패널: 초록 찾기(kind=abstract) · 한국어 2~3문장 요약(brief) · 초록 전체 번역(translate). 캐시
            title = (body.get("title") or "").strip()
            if not title:
                self._send(400, {"error": "제목이 없습니다"})
                return
            kind = body.get("kind") if body.get("kind") in ("brief", "translate", "abstract") else "brief"
            base_key = str(body.get("id") or "") or hashlib.md5(title.encode("utf-8")).hexdigest()
            cache = _load_brief_cache()
            abstract = (body.get("abstract") or "").strip()
            if not abstract:   # OpenAlex 에 없던 초록: 캐시 → 보유 PDF·Crossref·Semantic Scholar·Elsevier
                abstract = cache.get(base_key + "|abs") or find_abstract(body.get("doi") or "", body.get("owned") or "")
                if abstract and not cache.get(base_key + "|abs"):
                    cache[base_key + "|abs"] = abstract
                    _save_brief_cache(cache)
            if kind == "abstract":
                if abstract:
                    self._send(200, {"abstract": abstract})
                else:
                    self._send(404, {"error": "초록을 못 찾았습니다 — 보유 PDF·Scopus(환경설정의 Elsevier API 키)·Crossref·Semantic Scholar 어디에도 없습니다"})
                return
            key = base_key + ("|tr" if kind == "translate" else "")
            if cache.get(key):
                self._send(200, {"brief": cache[key], "cached": True, "abstract": abstract})
                return
            if not engine_exe():
                self._send(503, {"error": engine_missing_msg()})
                return
            if kind == "translate":
                if not abstract:
                    self._send(400, {"error": "초록이 없어 번역할 수 없습니다"})
                    return
                prompt = ("다음 논문 초록을 한국어로 번역해라. 요약하지 말고 문장을 빠뜨리지 말 것. 전문 용어는 자연스러운 한국어로 쓰되 "
                          "처음 나올 때 괄호에 영어를 병기. 번역문만 출력하고 머리말·설명은 쓰지 마라.\n\n제목: {}\n초록: {}").format(title, abstract)
            else:
                prompt = ("다음 논문을 한국어로 2~3문장으로 아주 짧게 요약해라. 무엇을 어떻게 했고 무엇을 밝혔는지, 왜 볼 만한지. "
                          "제목·초록에 없는 내용은 지어내지 말고, 초록이 없으면 제목만으로 알 수 있는 범위에서 한 문장으로. "
                          "요약 문장만 쓰고 머리말·제목 반복·따옴표는 쓰지 마라.\n\n"
                          "제목: {}\n저자·연도: {} {}\n초록: {}").format(title, body.get("author") or "", body.get("year") or "", abstract or "(없음)")
            out = claude_text(prompt, timeout=180, model="sonnet")
            if not out:
                self._send(502, {"error": "Claude 응답이 없습니다"})
                return
            cache[key] = out
            _save_brief_cache(cache)
            self._send(200, {"brief": out, "cached": False, "abstract": abstract})
        elif self.path == "/api/smart":
            q = (body.get("q") or "").strip()
            year = str(body.get("year") or "")
            if not q:
                self._send(400, {"error": "검색어가 없습니다"})
                return
            plan = body.get("plan") if isinstance(body.get("plan"), dict) else None   # 화면에서 고친 검색 계획으로 다시 검색
            key = ("smart:" + q + "|" + year + ("|" + hashlib.md5(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:10] if plan else ""), "smart")
            job = _jobs.get(key)
            if job and job.get("status") == "done" and body.get("fresh"):   # 「다시 검색」 — 끝난 결과는 서버를 끌 때까지 남아 같은 검색어로는 늘 옛 결과가 왔다. fresh 면 버리고 새로 찾는다
                job = None
            if not job or job.get("status") == "error":
                _jobs[key] = {"status": "running", "stage": "시작", "t0": time.time()}
                threading.Thread(target=_run_smart_safe, args=(q, year, key, plan), daemon=True).start()
            self._send(200, {"key": key[0]})
        elif self.path == "/api/generate":
            name = os.path.basename(body.get("file", ""))
            kind = body.get("kind", "summary")
            ext = body.get("ext")  # 보관소에 없는 외부 논문 시드 {id, title, doi}
            if ext and kind == "map" and ext.get("id"):
                name = "ext_" + re.sub(r"[^A-Za-z0-9]", "", ext["id"])
            elif kind not in ("summary", "translation", "map") or not os.path.isfile(os.path.join(ARCHIVE, name)):
                self._send(400, {"error": "bad request"})
                return
            if body.get("force") and os.path.isfile(gen_path(name, kind)):
                try:
                    os.remove(gen_path(name, kind))  # 다시 생성: 기존 결과 삭제 후 새로
                except OSError:
                    pass
            if os.path.isfile(gen_path(name, kind)):
                self._send(200, {"status": "done"})
                return
            key = (name, kind)
            job = _jobs.get(key)
            if job and job["status"] == "running":
                self._send(200, {"status": "running"})
                return
            _jobs[key] = {"status": "running"}
            threading.Thread(target=run_generation, args=(name, kind, ext), daemon=True).start()
            self._send(200, {"status": "running", "name": name})
        elif self.path == "/api/open":
            name = os.path.basename(body.get("file", ""))
            path = os.path.join(ARCHIVE, name)
            if os.path.isfile(path):
                os.startfile(path)
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "file not found"})
        elif self.path == "/api/tags":
            name = os.path.basename(body.get("file", ""))
            with _lock:
                tags = load_json(TAGS_PATH, {})
                entry = tags.get(name, {})  # title 등 기존 정보 유지
                entry["labels"] = list(body.get("labels", []))
                entry["suggested"] = list(body.get("suggested", []))
                entry["rejected"] = list(body.get("rejected", []))
                tags[name] = entry
                save_json(TAGS_PATH, tags)
            self._send(200, {"ok": True})
        elif self.path == "/api/labels":
            # 라벨 체계: 편집 op(add_label 기본 | rename/delete/move_label | add/rename/delete_group | reorder_groups | add/rename/delete_subgroup | forget_new)
            # + propose(Claude 체계 제안) | apply_proposal(mode replace/merge) | reclassify_all
            op = body.get("op") or "add_label"
            if op == "propose":
                try:
                    prop = propose_taxonomy(body.get("field", ""), body.get("use_titles", True), body.get("n_groups", 6), body.get("keep_existing", True))
                except Exception as e:
                    return self._send(200, {"error": str(e)[:300]})
                return self._send(200, {"proposal": prop} if prop else {"error": "Claude 가 체계를 만들지 못했습니다 (로그인·사용량 확인 후 다시)"})
            if op == "apply_proposal":
                prop = body.get("proposal") or {}
                if not prop.get("groups"):
                    return self._send(400, {"error": "제안이 비어 있습니다"})
                return self._send(200, {"ok": True, "groups": apply_taxonomy(prop, body.get("mode", "merge"))})
            if op == "reclassify_all":
                return self._send(200, {"ok": reclassify_all(), "reclass": dict(_reclass)})
            if op == "nudge_later":   # 홈의 체계 권유를 '나중에' — 지금 편수를 적어 두고 같은 폭만큼 더 늘면 다시 권한다
                with _lock:
                    g = load_json(LABELS_PATH, {}); label_meta(g)["알림보류편수"] = len(archive_pdfs()); save_json(LABELS_PATH, g)
                return self._send(200, {"ok": True})
            self._send(200, {"ok": True, "groups": edit_labels(body)})
        else:
            self._send(404, {"error": "not found"})


def _port_answers():
    """이 포트에 이미 서버가 답하고 있는가"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        return probe.connect_ex(("127.0.0.1", PORT)) == 0
    finally:
        probe.close()


def main():
    if _port_answers():
        return  # 이미 실행 중
    for d in (ARCHIVE, GEN_DIR, MAPS_DIR, NOTES_DIR):   # 처음 실행(새 컴퓨터)이면 데이터 폴더를 만들어 둔다
        os.makedirs(d, exist_ok=True)
    # 포트를 먼저 잡는다 — 잡은 프로세스만 배경 작업(자동 번역·학습·사본 맞추기 …)을 돌린다 (2026-11-11).
    # 위의 확인만으로는 같은 순간에 켜진 두 서버(부팅 뒤의 자동 시작과 서버 지킴이, 바로가기를 연달아 누름)가 서로를 못 보고 둘 다 지나갈 수 있고,
    # 주소 재사용이 켜져 있으면 윈도우는 둘을 같은 포트에 함께 묶어 준다(작은 서버 둘로 시험해 확인 — 요청은 먼저 묶인 쪽만 받고 배경 작업은 둘 다 돈다).
    # 실제로 둘이 뜬 것을 본 적은 없다 — 미리 막아 두는 것이다. _Server 가 주소 재사용을 끄므로 둘째는 여기서 묶지 못한다.
    srv = None
    for _ in range(20):
        try:
            srv = _Server(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            if _port_answers():
                return          # 같은 순간에 켜진 다른 서버가 먼저 잡았다 — 그쪽에 맡기고 끝낸다
            time.sleep(0.5)     # 막 꺼진 서버의 포트가 아직 풀리지 않았다 — 잠깐 뒤 다시
    if srv is None:
        return
    threading.Thread(target=refresh_new_papers, daemon=True).start()
    threading.Thread(target=libnet_build, daemon=True).start()   # 서재 인용 이웃 색인 (새 논문만, 배경)
    threading.Thread(target=eq_backfill, daemon=True).start()    # 수식 전사 밀린 것 — 90초 뒤부터 2편씩 (사용자 2026-11-07: '전사는 무조건')
    corpus.start()   # 서재 학습 — 설정의 시간대에 배경으로(편마다 한 번, 하루 상한)
    shelf.start()   # Claude 채팅이 보는 폴더 — 켜 두었으면 30초마다 바뀐 것을 맞춘다
    autotr.start()  # 자동 번역 — 새 논문은 들어오면 번역, 옛 판은 밤에 다시 (⚙ 설정 → AI 에서 켠다)
    libindex.start()   # 서재 문장 색인 — 25초 뒤 배경에서 만든다(연구 노트의 첫 물음이 기다리지 않게)
    threading.Thread(target=backup_loop, daemon=True).start()   # 백업 폴더가 정해져 있고 「매일 자동으로」 가 켜져 있으면 새벽에 한 번
    srv.serve_forever()


if __name__ == "__main__":
    main()
