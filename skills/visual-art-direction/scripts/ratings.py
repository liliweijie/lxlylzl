"""Local blind-review ledger and per-topic visual preference model (standard library)."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from statistics import mean
import sys
import unicodedata

TZ = timezone(timedelta(hours=8))
HOME = Path.home() / ".codex" / "visual-art-direction"
SLOTS = "ABCD"
KINDS = ("真实作品", "AI作品", "原创草图")
PACK_KINDS = KINDS + ("混合作品",)
AXES = {
    "重心": ("居中", "偏置"), "动线": ("平直", "斜向"),
    "留白": ("紧凑", "疏朗"), "层次": ("平面", "纵深"),
    "景别": ("近景", "远景"), "光质": ("柔光", "硬光"),
    "明暗": ("低反差", "高反差"), "色彩": ("克制", "浓烈"),
    "色温": ("偏冷", "偏暖"), "视角": ("平视", "俯视"),
}
DDL = """
CREATE TABLE IF NOT EXISTS packs(day TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refs(ref TEXT PRIMARY KEY, day TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, day TEXT NOT NULL,
    slot TEXT NOT NULL, score REAL, note TEXT, changed TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS changes ON events(day,slot,id);
CREATE TABLE IF NOT EXISTS lessons(id INTEGER PRIMARY KEY, day TEXT NOT NULL,
    topic TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
    UNIQUE(day,revision,body));
CREATE TABLE IF NOT EXISTS trials(id INTEGER PRIMARY KEY, lesson INTEGER NOT NULL,
    output TEXT NOT NULL, applied TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(lesson,output));
CREATE TABLE IF NOT EXISTS comparisons(id INTEGER PRIMARY KEY, trial INTEGER NOT NULL,
    day TEXT NOT NULL, candidate TEXT NOT NULL, baseline TEXT NOT NULL, revision INTEGER NOT NULL,
    UNIQUE(trial,day,candidate,baseline,revision));
CREATE TABLE IF NOT EXISTS reactions(id INTEGER PRIMARY KEY, trial INTEGER NOT NULL,
    verdict TEXT NOT NULL, quote TEXT NOT NULL, changed TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS models(topic TEXT PRIMARY KEY, result TEXT NOT NULL);
"""


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def check(condition, why):
    if not condition:
        raise ValueError(why)


def validate(pack):
    check(isinstance(pack, dict) and pack.get("kind") in PACK_KINDS, "kind 应为真实作品、AI作品、原创草图或混合作品")
    for field in ("topic", "theme"):
        check(isinstance(pack.get(field), str) and pack[field].strip(), f"缺少 {field}")
    items = pack.get("items")
    check(isinstance(items, list) and len(items) == 4, "每期固定 4 张，按 A–D 排列")
    for item in items:
        check(isinstance(item, dict) and set(item) == {"ref", "description", "traits"},
              "每图只填 ref、description、traits，登记时不含评分")
        for key in ("ref", "description"):
            check(isinstance(item[key], str) and item[key].strip() == item[key] and item[key],
                  f"{key} 不能为空或带首尾空格")
        traits = item["traits"]
        check(isinstance(traits, dict) and traits, "按图填写至少一项可见特征")
        for axis, value in traits.items():
            check(axis in AXES and value in AXES[axis], f"无效特征 {axis}={value}")
    check(len({x["ref"] for x in items}) == 4, "同组引用重复，四格图需标明各自的位置")
    check(set(pack) in ({"topic", "theme", "kind", "items"}, {"topic", "theme", "kind", "items", "concept"}), "图组字段不匹配")
    if "concept" in pack:
        check(isinstance(pack["concept"], str) and pack["concept"].strip(), "概念不能为空")


def register(db, day, pack):
    validate(pack)
    data = dump(pack)
    old = db.execute("SELECT content FROM packs WHERE day=?", (day,)).fetchone()
    if old:
        check(old[0] == data, "当天已登记，不能覆盖或更换 A–D 对应关系")
        return
    for item in pack["items"]:
        ref = item["ref"]
        used = db.execute("SELECT day FROM refs WHERE ref=?", (ref,)).fetchone()
        if used:
            raise ValueError(f"这个引用已用于 {used[0]}，请换图")
        db.execute("INSERT INTO refs VALUES (?,?)", (ref, day))
    db.execute("INSERT INTO packs VALUES (?,?)", (day, data))


def parse_scores(raw):
    raw = unicodedata.normalize("NFKC", raw).upper().strip()
    raw = re.sub(r"([ABCD])\s*[:=]?\s*", r"\1", raw)
    parts = [s for s in re.split(r"[\s,、;]+", raw) if s]
    labelled = any(s[0] in SLOTS for s in parts)
    check(parts and (labelled or len(parts) == 4), "请给 4 个分数，或明确标注 A–D")
    scores = {}
    seen = set()
    for i, token in enumerate(parts):
        if labelled:
            check(token[0] in SLOTS, "不可混用有编号和无编号的分数")
            slot, value = token[0], token[1:]
        else:
            slot, value = SLOTS[i], token
        check(slot not in seen, f"{slot} 重复")
        seen.add(slot)
        if value in ("-", "跳过"):
            continue
        if value == "撤":
            scores[slot] = None
        else:
            check(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) and 1 <= float(value) <= 10,
                  f"{slot} 需要 1–10 分，- 表示跳过")
            scores[slot] = float(value)
    return scores


def current(db, day):
    row = db.execute("SELECT content FROM packs WHERE day=?", (day,)).fetchone()
    check(row, f"{day} 没有登记图组")
    pack = json.loads(row[0])
    for slot, item in zip(SLOTS, pack["items"]):
        last = db.execute("SELECT score,note FROM events WHERE day=? AND slot=? "
                          "ORDER BY id DESC LIMIT 1", (day, slot)).fetchone()
        item.update(slot=slot, score=last[0] if last else None, note=last[1] if last else None)
    return pack


def report(db, day):
    pack = current(db, day)
    scored = {x["slot"]: x["score"] for x in pack["items"] if x["score"] is not None}
    ranked = sorted(scored, key=scored.get, reverse=True)
    pack.update(day=day, rated=len(scored), average=round(mean(scored.values()), 2) if scored else None,
                ranking=[(k, scored[k]) for k in ranked])
    return pack


def rate(db, day, raw, notes):
    pack = current(db, day)
    scores = parse_scores(raw)
    reasons = {}
    for pair in notes:
        k, sep, v = pair.partition("=")
        k = k.upper()
        check(sep and k in scores and scores[k] is not None and k not in reasons and v.strip(),
              "评语请用 --note 'A=原因'，并给出对应的分数")
        reasons[k] = v.strip()
    changed = []
    for key, score in scores.items():
        old = pack["items"][SLOTS.index(key)]
        note = reasons.get(key, old["note"] if score == old["score"] else None)
        if (score, note) == (old["score"], old["note"]):
            continue
        db.execute("INSERT INTO events(day,slot,score,note,changed) VALUES(?,?,?,?,?)",
                   (day, key, score, note, datetime.now(TZ).isoformat()))
        changed.append(key)
    model = train(db, pack["topic"])
    db.execute("INSERT OR REPLACE INTO models VALUES (?,?)", (pack["topic"], dump(model)))
    return dict(changed=changed, batch=report(db, day), model=model)


def solve(matrix, values):
    # Ridge makes the normal equations positive definite, including tied predictors.
    rows = [row[:] + [v] for row, v in zip(matrix, values)]
    for i, pivot in enumerate(rows):
        div = pivot[i]
        pivot[:] = [v / div for v in pivot]
        for j, other in enumerate(rows):
            if i != j:
                scale = other[i]
                other[:] = [x - scale * y for x, y in zip(other, pivot)]
    return [row[-1] for row in rows]


def train(db, topic, concept=None):
    """Fit a regularized within-day linear preference model, equally weighting each day."""
    n = len(AXES)
    gram = [[0.0] * n for _ in range(n)]
    target = [0.0] * n
    contrasts = defaultdict(list)
    total = compared = 0
    for day, raw in db.execute("SELECT day,content FROM packs ORDER BY day"):
        metadata = json.loads(raw)
        if metadata["topic"] != topic or (concept and metadata.get("concept") != concept):
            continue
        items = [x for x in current(db, day)["items"] if x["score"] is not None]
        total += len(items)
        if len(items) < 2:
            continue
        y = [x["score"] for x in items]
        center = mean(y)
        columns = []
        for axis, (low, high) in AXES.items():
            labels = [x["traits"].get(axis) for x in items]
            if low not in labels or high not in labels:
                columns.append([0.0] * len(items))
                continue
            left = [s for s, label in zip(y, labels) if label == low]
            right = [s for s, label in zip(y, labels) if label == high]
            contrasts[axis].append(mean(right) - mean(left))
            p = len(right) / (len(left) + len(right))
            columns.append([0.0 if v is None else float(v == high) - p for v in labels])
        if any(any(col) for col in columns):
            compared += 1
        for i, xi in enumerate(columns):
            target[i] += sum(a * (s - center) for a, s in zip(xi, y)) / len(y)
            for j, xj in enumerate(columns):
                gram[i][j] += sum(a * b for a, b in zip(xi, xj)) / len(y)
    regularized = [row[:] for row in gram]
    for i in range(n):
        regularized[i][i] += 0.5
    weights = solve(regularized, target)
    evidence = []
    for i, axis in enumerate(AXES):
        diffs = contrasts[axis]
        if not diffs:
            continue
        w = weights[i]
        aligned = sum(d * w > 0 for d in diffs)
        confounded = [name for j, name in enumerate(AXES) if i != j and gram[j][j] > 0
                      and abs(gram[i][j]) >= 0.95 * math.sqrt(gram[i][i] * gram[j][j])]
        usable = (len(diffs) >= 3 and aligned / len(diffs) >= .75 and
                  abs(w) >= .5 and not confounded)
        evidence.append(dict(axis=axis, days=len(diffs), aligned=aligned,
                             mean_gap=round(mean(diffs), 3), weight=round(w, 3),
                             linked=confounded, use=AXES[axis][int(w > 0)] if usable else None))
    evidence.sort(key=lambda x: -abs(x["weight"]))
    return dict(topic=topic, concept=concept, scored=total, comparison_days=compared, evidence=evidence,
                suggest=[{x["axis"]: x["use"]} for x in evidence if x["use"]][:3])


def batch_day(raw):
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:~([2-9]))?", raw)
    check(match, "批次格式应为 YYYY-MM-DD 或 YYYY-MM-DD~2")
    return date.fromisoformat(match[1]).isoformat() + ("~" + match[2] if match[2] else "")


def plan(db, day):
    recent = []
    for d, data in db.execute("SELECT day,content FROM packs WHERE day<=? ORDER BY day DESC LIMIT 14",
                              (day + "~z",)):
        pack = json.loads(data)
        recent.append(dict(day=d, kind=pack["kind"], theme=pack["theme"], topic=pack["topic"],
                           rated=report(db, d)["rated"]))
    if recent and recent[0]["day"].split("~")[0] == day:
        return dict(day=day, existing=report(db, recent[0]["day"]), recent=recent)
    kind = KINDS[(KINDS.index(recent[0]["kind"]) + 1) % len(KINDS)] if recent and recent[0]["kind"] in KINDS else KINDS[0]
    return dict(day=day, kind=kind, recent=recent, axes=AXES)


def revision(db, day):
    return db.execute("SELECT COALESCE(MAX(id),0) FROM events WHERE day=?", (day,)).fetchone()[0]


def read_payload(path):
    return json.loads(sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8"))


def learn(db, day, body):
    pack = current(db, day)
    keys = {"basis", "scope", "reading", "alternative", "action", "protect", "check"}
    check(isinstance(body, dict) and set(body) == keys | {"evidence"}, "解读字段不全或未知")
    check(all(isinstance(body[k], str) and body[k].strip() for k in keys), "请写出具体解读与验收动作")
    ev = body["evidence"]
    check(isinstance(ev, dict) and ev and all(isinstance(v, str) and v.strip() for v in ev.values()),
          "evidence 需按编号写实际可见的依据")
    scored = {x["slot"]: x for x in pack["items"] if x["score"] is not None}
    check(set(ev) <= set(scored), "不能引用未评分图")
    if body["basis"] == "用户说明":
        check(any(scored[k]["note"] for k in ev), "将用户的实际评语用 --note 记在对应图上")
    else:
        check(body["basis"] == "对照推断" and len({scored[k]["score"] for k in ev}) > 1,
              "推断需要同组不同分数的实图证据，平分时不猜原因")
    rev = revision(db, day)
    data = dump(body)
    db.execute("INSERT OR IGNORE INTO lessons(day,topic,revision,body) VALUES(?,?,?,?)",
               (day, pack["topic"], rev, data))
    key = db.execute("SELECT id FROM lessons WHERE day=? AND revision=? AND body=?",
                     (day, rev, data)).fetchone()[0]
    return dict(lesson=key, day=day, topic=pack["topic"], basis=body["basis"])


def lesson_state(db, key):
    row = db.execute("SELECT day,revision,body FROM lessons WHERE id=?", (key,)).fetchone()
    check(row, "找不到这条解读")
    day, rev, raw = row
    body = json.loads(raw)
    if rev != revision(db, day):
        return dict(id=key, day=day, status="原评分已变，需重读")
    last = db.execute("SELECT verdict,quote FROM reactions r JOIN trials t ON t.id=r.trial "
                      "WHERE t.lesson=? ORDER BY r.id DESC LIMIT 1", (key,)).fetchone()
    status = {"支持": "得到支持", "否定": "停用", "不确定": "待验证"}[last[0]] if last else (
        "用户明确" if body["basis"] == "用户说明" else "待验证")
    if status == "停用":
        return dict(id=key, day=day, status=status, scope=body["scope"], feedback=last[1])
    rated = current(db, day)["items"]
    proof = {x["slot"]: [x["score"], x["note"]] for x in rated if x["slot"] in body["evidence"]}
    return dict(id=key, day=day, status=status, feedback=last[1] if last else None,
                scores=proof, **body)


def trial(db, key, output, applied):
    state = lesson_state(db, key)
    check(state["status"] in ("用户明确", "得到支持", "待验证"), "该解读不再可用，请重新核对")
    check(output.strip() and applied.strip(), "需注明实际出图及看图后的结果")
    db.execute("INSERT OR IGNORE INTO trials(lesson,output,applied,created) VALUES(?,?,?,?)",
               (key, output, applied, datetime.now(TZ).isoformat()))
    trial_id, original = db.execute("SELECT id,applied FROM trials WHERE lesson=? AND output=?",
                                    (key, output)).fetchone()
    check(original == applied, "同一出图已登记，请核对")
    return dict(trial=trial_id, lesson=key, output=output)


def feedback(db, trial_id, verdict, quote):
    found = db.execute("SELECT lesson FROM trials WHERE id=?", (trial_id,)).fetchone()
    check(found and quote.strip(), "请核对试验编号和用户反馈")
    last = db.execute("SELECT verdict,quote FROM reactions WHERE trial=? ORDER BY id DESC LIMIT 1",
                      (trial_id,)).fetchone()
    if last != (verdict, quote):
        db.execute("INSERT INTO reactions(trial,verdict,quote,changed) VALUES(?,?,?,?)",
                   (trial_id, verdict, quote, datetime.now(TZ).isoformat()))
    return lesson_state(db, found[0])


def compare(db, trial_id, day, candidate, baseline):
    row = db.execute("SELECT l.topic FROM trials t JOIN lessons l ON t.lesson=l.id WHERE t.id=?",
                     (trial_id,)).fetchone()
    check(row, "找不到生图试验")
    pack = current(db, day)
    check(pack["topic"] == row[0], "对比需要同题材")
    check(candidate in SLOTS and len(candidate) == 1 and baseline in SLOTS and len(baseline) == 1
          and candidate != baseline, "请指定两个不同图号")
    scores = {x["slot"]: x["score"] for x in pack["items"]}
    check(scores[candidate] is not None and scores[baseline] is not None, "两张图都需用户评分")
    rev = revision(db, day)
    db.execute("INSERT OR IGNORE INTO comparisons(trial,day,candidate,baseline,revision) VALUES(?,?,?,?,?)",
               (trial_id, day, candidate, baseline, rev))
    return dict(trial=trial_id, day=day, candidate=candidate, baseline=baseline,
                scores=[scores[candidate], scores[baseline]],
                difference=round(scores[candidate] - scores[baseline], 2),
                caution="分差是观察结果，仍需检查其他变化和用户说明")


def comparisons(db, topic, concept=None):
    result = []
    for trial_id, day, a, b, rev in db.execute(
        "SELECT c.trial,c.day,c.candidate,c.baseline,c.revision FROM comparisons c "
        "JOIN trials t ON t.id=c.trial JOIN lessons l ON l.id=t.lesson "
        "WHERE l.topic=? ORDER BY c.id DESC LIMIT 12", (topic,)):
        if concept:
            raw = db.execute("SELECT content FROM packs WHERE day=?", (day,)).fetchone()
            if not raw or json.loads(raw[0]).get("concept") != concept:
                continue
        if rev == revision(db, day):
            pack = current(db, day)
            scores = {x["slot"]: x["score"] for x in pack["items"]}
            result.append(dict(trial=trial_id, day=day, candidate=a, baseline=b,
                               difference=round(scores[a] - scores[b], 2)))
    return result


def guide(db, topic, concept=None):
    rows = db.execute("SELECT result FROM models ORDER BY topic")
    profiles = [json.loads(row[0]) for row in rows]
    check(not concept or topic, "指定概念时需同时指定题材")
    if not topic:
        return [dict(topic=p["topic"], scored=p["scored"], comparison_days=p["comparison_days"])
                for p in profiles]
    model = next((p for p in profiles if p["topic"] == topic), None)
    if concept or not model:
        model = train(db, topic, concept)
    active, blocked, stale = [], [], set()
    for key, in db.execute("SELECT id FROM lessons WHERE topic=? ORDER BY id DESC", (topic,)):
        state = lesson_state(db, key)
        if concept:
            raw = db.execute("SELECT content FROM packs WHERE day=?", (state["day"],)).fetchone()
            if not raw or json.loads(raw[0]).get("concept") != concept:
                continue
        if state["status"] == "停用":
            blocked.append(state)
        elif state["status"] == "原评分已变，需重读":
            stale.add(state["day"])
        else:
            active.append(state)
    active.sort(key=lambda s: s["status"] == "待验证")
    recent = db.execute("SELECT t.id,t.lesson,t.output,t.applied FROM trials t JOIN lessons l "
                        "ON t.lesson=l.id WHERE l.topic=? ORDER BY t.id DESC LIMIT 6", (topic,))
    if concept:
        allowed = {x["id"] for x in active + blocked}
        recent = [row for row in recent if row[1] in allowed]
    return dict(lessons=active[:12], stop=blocked[:8], reread=sorted(stale - {s["day"] for s in active}),
                recent_trials=[dict(trial=k, lesson=l, output=o, observed=a) for k,l,o,a in recent],
                comparisons=comparisons(db, topic, concept),
                model=model)


def main():
    cli = argparse.ArgumentParser(description="每日四图盲评与本地偏好模型")
    cli.add_argument("--home", type=Path, default=HOME, help="独立数据目录，演练请指定临时路径")
    sub = cli.add_subparsers(dest="action", required=True)
    for name in ("plan", "register", "rate", "report", "learn"):
        cmd = sub.add_parser(name)
        if name == "plan":
            cmd.add_argument("day", nargs="?", default=datetime.now(TZ).date().isoformat())
        else:
            cmd.add_argument("day", help="出题日期 YYYY-MM-DD")
        if name in ("register", "learn"):
            cmd.add_argument("file", help="图组或解读 JSON 路径，- 从标准输入读取")
        elif name == "rate":
            cmd.add_argument("scores", help="如 '8 6 9 7' 或 'A8 C9.5'")
            cmd.add_argument("--note", action="append", default=[], help="如 'A=喜欢留白'")
    guide_cmd = sub.add_parser("guide")
    guide_cmd.add_argument("topic", nargs="?")
    guide_cmd.add_argument("--concept", help="按传播概念筛选，如清凉感")
    trial_cmd = sub.add_parser("trial")
    trial_cmd.add_argument("lesson", type=int)
    trial_cmd.add_argument("output")
    trial_cmd.add_argument("applied")
    review = sub.add_parser("feedback")
    review.add_argument("trial", type=int)
    review.add_argument("verdict", choices=("支持", "否定", "不确定"))
    review.add_argument("quote")
    cmp_cmd = sub.add_parser("compare")
    cmp_cmd.add_argument("trial", type=int)
    cmp_cmd.add_argument("day")
    cmp_cmd.add_argument("candidate", choices=list(SLOTS))
    cmp_cmd.add_argument("baseline", choices=list(SLOTS))
    args = cli.parse_args()
    os.umask(0o077)
    try:
        args.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(args.home / "ratings.sqlite3", timeout=10)
        db.executescript(DDL)
        with db:
            if args.action in ("rate", "register", "learn", "trial", "feedback", "compare"):
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("BEGIN")
            if args.action == "guide":
                result = guide(db, args.topic, args.concept)
            elif args.action == "trial":
                result = trial(db, args.lesson, args.output, args.applied)
            elif args.action == "compare":
                result = compare(db, args.trial, batch_day(args.day),
                                 args.candidate, args.baseline)
            elif args.action == "feedback":
                result = feedback(db, args.trial, args.verdict, args.quote)
            else:
                d = batch_day(args.day)
                if args.action == "register":
                    register(db, d, read_payload(args.file))
                    result = report(db, d)
                elif args.action == "learn":
                    result = learn(db, d, read_payload(args.file))
                elif args.action == "rate":
                    result = rate(db, d, args.scores, args.note)
                elif args.action == "plan":
                    result = plan(db, d)
                else:
                    result = report(db, d)
        db.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, sqlite3.Error) as error:
        cli.error(str(error))


if __name__ == "__main__":
    main()
