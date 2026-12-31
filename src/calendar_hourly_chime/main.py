"""CLI 入口。"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import countdown, dnd, ical, player, rules, sounds, tts
from .config import APP, DEFAULT_CONFIG_PATH, STATE_DIR, Config, HolidayConfig, load_config

log = logging.getLogger(__package__)

# スケジューラは 5 分ごと (毎時 x4:00, x9:00) に起動し、起動 30 秒後からの 5 分間の Cue を受け持つ
# (例: 14:54:00 起動 → 14:54:30〜14:59:30)。30 秒は合成・PowerShell 起動の余裕
INTERVAL = timedelta(minutes=5)
PHASE = timedelta(minutes=4)  # 起動時刻の分 (5 で割った余り)
LEAD = timedelta(seconds=30)
GRACE = timedelta(seconds=30)  # 起動時刻の揺れの許容


def setup_logging(verbose: bool) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(STATE_DIR / f"{APP}.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.addHandler(fh)
    root.addHandler(sh)
    # 通信ライブラリの DEBUG ログは URL (非公開 URL・キー入り) をそのまま出すので常に抑える
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def next_target(now: datetime) -> datetime:
    """now - GRACE 以降で最初の正時。"""
    t = now - GRACE
    floor = t.replace(minute=0, second=0, microsecond=0)
    return floor if floor == t else floor + timedelta(hours=1)


def grid_floor(t: datetime) -> datetime:
    """t 以前で最後のスケジューラ起動時刻 (x4:00 / x9:00)。"""
    u = t - PHASE
    return u.replace(minute=u.minute - u.minute % 5, second=0, microsecond=0) + PHASE


def window_of(now: datetime) -> tuple[datetime, datetime]:
    """now に起動したときに受け持つ [start, end)。"""
    base = grid_floor(now + GRACE)
    return base + LEAD, base + LEAD + INTERVAL


def chime_events(events: list[ical.Event], cfg: Config) -> list[ical.Event]:
    """時報・予定通知・予定中の判定に使う予定。カウントダウン専用カレンダーの予定は独立させるので除く。"""
    return [e for e in events if e.calendar not in cfg.countdown.dedicated]


def collect(
    start: datetime, end: datetime, events: list[ical.Event], cfg: Config, registered_before: datetime | None
) -> list[rules.Cue]:
    """start <= at < end の時報・予定通知・カウントダウン (重なり解決済み)。
    コマンド登録のカウントダウンは registered_before より前に登録されたものだけ。"""
    cds = countdown.from_events(events, cfg) + [
        c for c in countdown.load() if registered_before is None or c.created < registered_before
    ]
    evs = chime_events(events, cfg)
    cd_cues = [q for cd in cds for q in countdown.cues_of(cd, cfg, evs) if start <= q.at < end]
    return rules.resolve(rules.plan_window(start, end, evs, cfg) + cd_cues, cfg)


def play_cues(cues: list[rules.Cue], cfg: Config) -> None:
    items = []
    for c in cues:
        if c.silent:
            continue
        wav, anchor = render(c, cfg)
        items.append(player.Scheduled(wav, c.at.timestamp() - anchor, c.label))
    items.sort(key=lambda i: i.at)
    player.play_scheduled(items, cfg.player)


def get_events(cfg: Config, around: datetime, hours_after: float, refresh: bool) -> list[ical.Event]:
    return ical.load_events(
        cfg.calendars,
        around - timedelta(days=1),  # 前日からの終日・長時間予定も拾う
        around + timedelta(hours=hours_after),
        cfg.timezone,
        max_age_minutes=0 if refresh else cfg.refresh_minutes,
    )


def render(cue: rules.Cue, cfg: Config) -> tuple[Path, float]:
    """(wav, アンカー秒) を返す。"""
    voice = tts.synthesize(cue.text, cfg.tts) if cue.text else None
    return sounds.compose(cue.sound, voice, cfg.sounds, cue.volume * cfg.volume)


def describe(cue: rules.Cue) -> str:
    what = " + ".join(x for x in (cue.sound, cue.text and f"「{cue.text}」") if x) or "(鳴らさない)"
    if not cue.silent and cue.volume != 1.0:
        what += f" (音量{cue.volume:.0%})"
    return f"{cue.at:%m/%d %H:%M:%S} {cue.label:<7} {what}  [{cue.reason}]"


def dnd_sync(at: datetime, events: list[ical.Event], cfg: Config) -> None:
    """at の時点の予定に合わせて応答不可を切り替える。"""
    current = dnd.is_on()
    if current is None:
        return
    busy = rules.busy_at(at, events)
    action, st, reason = dnd.decide(at, busy, current, dnd.load(), cfg.dnd.first_run_off)
    if action is not None and not dnd.set_on(action):
        # オンにできなかった → 自分がオンにしたのではない。オフにできなかった → 次の実行でまたオフにする
        st.managed = not action
    dnd.save(st)
    log.info("応答不可: %s → %s (%s)", "オン" if current else "オフ", "そのまま" if action is None else ("オン" if action else "オフ"), reason)


def dnd_events(events: list[ical.Event], cfg: Config) -> list[ical.Event]:
    """応答不可にする時間 = 予定を前後に before / after だけ広げたもの (続く予定は重なって途切れない)。
    「予定なし」の予定は busy_at が除く。"""
    return [
        replace(e, start=e.start - cfg.dnd.before, end=e.end + cfg.dnd.after)
        for e in chime_events(events, cfg)
        if not e.all_day
    ]


def dnd_worker(start: datetime, end: datetime, events: list[ical.Event], cfg: Config) -> None:
    """[start, end) の間、start と「応答不可にする時間」の始まり・終わりに応答不可を合わせる。"""
    events = dnd_events(events, cfg)
    times = sorted({start} | {t for e in events for t in (e.start, e.end) if start < t < end})
    for t in times:
        # 境目ちょうどだと sleep の誤差で手前に起きることがあるので、1 秒過ぎてから判定する
        wait = t.timestamp() + 1 - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            dnd_sync(datetime.now(cfg.timezone), events, cfg)
        except Exception:
            log.exception("応答不可の切り替えに失敗")


def cmd_run(args: argparse.Namespace, cfg: Config) -> int:
    now = datetime.fromisoformat(args.at).replace(tzinfo=cfg.timezone) if args.at else datetime.now(cfg.timezone)
    start, end = window_of(now)
    events = get_events(cfg, start, 3, refresh=False)
    cues = [c for c in collect(start, end, events, cfg, start - LEAD) if args.all or not c.silent]
    log.debug("window %s-%s: %d cues", f"{start:%H:%M:%S}", f"{end:%H:%M:%S}", len(cues))
    for c in cues:
        log.info("%s", describe(c))
        if args.dry_run:
            print(describe(c))
    if args.dry_run:
        return 0
    worker = None
    if cfg.dnd.enabled:
        worker = threading.Thread(target=dnd_worker, args=(start, end, events, cfg), daemon=True)
        worker.start()
    play_cues(cues, cfg)
    tts.prune_cache(sounds.SLOT_CACHE)
    if worker:
        worker.join(timeout=max(0, end.timestamp() - time.time()) + 60)
    return 0


def cmd_dnd(args: argparse.Namespace, cfg: Config) -> int:
    if args.action == "status":
        on = dnd.is_on()
        print(f"応答不可: {'不明' if on is None else 'オン' if on else 'オフ'}  記録: {dnd.load()}")
        return 0
    return 0 if dnd.set_on(args.action == "on") else 1


def _offsets_text(offsets: tuple[int, ...] | None) -> str:
    return "設定どおり" if offsets is None else ",".join(map(str, offsets)) + "分前"


def cmd_countdown(args: argparse.Namespace, cfg: Config) -> int:
    now = datetime.now(cfg.timezone)
    if args.list:
        for c in countdown.load():
            if c.at > now:
                print(f"{c.id}  {c.at:%m/%d %H:%M}  {c.label or '-'}  {_offsets_text(c.offsets)}")
        for c in countdown.from_events(get_events(cfg, now, 24, refresh=False), cfg):
            if c.at > now:
                print(f"{'(cal)':<6}  {c.at:%m/%d %H:%M}  {c.source}")
        return 0
    if args.cancel:
        gone = countdown.remove(None if args.cancel == ["all"] else set(args.cancel))
        for c in gone:
            print(f"取り消し: {c.id} {c.at:%m/%d %H:%M}")
        if gone:
            print("※ 既に鳴らす準備に入った直近 5 分以内の分は鳴ります")
        return 0 if gone else 1
    if not args.time:
        print("時刻を指定してください (例: 15:30 / 1530 / +45)", file=sys.stderr)
        return 2

    at = countdown.parse_time(args.time, now)
    offsets = tuple(int(x) for x in args.offsets.split(",")) if args.offsets else None
    if offsets is not None:
        known = {int(s.before.total_seconds() // 60) for s in cfg.countdown.cues if s.before}
        if unknown := set(offsets) - known:
            print(f"countdown.cues に無い分前です: {sorted(unknown)} (設定: {sorted(known)})", file=sys.stderr)
            return 2
    cd = countdown.add(at, offsets, now, label=args.label)
    print(f"登録: {cd.id}  {at:%m/%d %H:%M} {cd.label or ''} に向けて {_offsets_text(offsets)}")

    # 既に起動済みのスケジューラはこの登録を知らないので、その受け持ち分は自分で鳴らす
    until = grid_floor(now) + LEAD + INTERVAL
    if any(now < q.at < until for q in countdown.cues_of(cd, cfg)):
        subprocess.Popen(
            [sys.executable, "-m", f"{__package__}.main", "-c", str(args.config), "countdown-play", cd.id, until.isoformat()],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=os.environ,
        )
    return 0


def cmd_countdown_play(args: argparse.Namespace, cfg: Config) -> int:
    """(内部用) 登録直後のカウントダウンのうち、until までの分を鳴らす。"""
    now = datetime.now(cfg.timezone)
    until = datetime.fromisoformat(args.until)
    cds = [c for c in countdown.load() if c.id == args.id]
    evs = chime_events(get_events(cfg, now, 1, refresh=False), cfg)
    cues = [q for cd in cds for q in countdown.cues_of(cd, cfg, evs) if now <= q.at < until]
    for c in cues:
        log.info("%s", describe(c))
    play_cues(cues, cfg)
    return 0


def _play_sequence(cues: list[rules.Cue], cfg: Config) -> None:
    rendered = []
    for c in cues:
        print(describe(c))
        rendered.append((render(c, cfg)[0], c.label))
    items = []
    t = time.time() + 2  # PowerShell の起動待ち
    for wav, name in rendered:
        items.append(player.Scheduled(wav, t, name))
        t += sounds.duration(wav) + 1.0
    player.play_scheduled(items, cfg.player)


def cmd_demo(args: argparse.Namespace, cfg: Config) -> int:
    """時報・予定通知・カウントダウンを、間を詰めて今すぐ鳴らす。"""
    now = datetime.now(cfg.timezone)
    if args.sounds:
        # 設定で使っている音を、どこで使うかの説明付きで 1 つずつ
        uses: dict[str, list[str]] = {}
        if cfg.hour_chime.sound:
            uses.setdefault(cfg.hour_chime.sound, []).append("時報")
        for kind, specs in (("予定", cfg.event_notice.cues), ("カウントダウン", cfg.countdown.cues)):
            for s in specs:
                if s.sound:
                    uses.setdefault(s.sound, []).append(f"{kind}{rules.spoken_duration(s.before)}")
        cues = []
        for name, where in uses.items():
            cues.append(rules.Cue("説明", now, None, "、".join(where), "demo"))
            cues.append(rules.Cue(name, now, name, None, "demo"))
        _play_sequence(cues, cfg)
        return 0

    cfg = replace(cfg, hour_chime=replace(cfg.hour_chime, weekday_hours=tuple(range(24))), holiday=HolidayConfig())
    target = next_target(now)
    sample = ical.Event("demo", "テスト", target + timedelta(minutes=30), target + timedelta(minutes=60), False)
    cues = [rules.plan_hour(target, [sample], cfg)]
    cues += rules.plan_event(sample.start, [sample], [sample], cfg)
    cues += countdown.cues_of(countdown.Countdown(sample.start, label="テスト"), cfg)
    if args.sound_only:
        cues = [replace(c, text=None, reason="sound-only") for c in cues if c.sound]
    _play_sequence(cues, cfg)
    return 0


def cmd_events(args: argparse.Namespace, cfg: Config) -> int:
    now = datetime.now(cfg.timezone)
    events = get_events(cfg, now, args.hours, refresh=args.refresh)
    busy_only = {c.name for c in cfg.calendars if c.busy_only}
    for e in events:
        if e.end <= now or e.start > now + timedelta(hours=args.hours):
            continue
        when = f"{e.start:%m/%d} 終日" if e.all_day else f"{e.start:%m/%d %H:%M}-{e.end:%H:%M}"
        title = "(時間枠のみ)" if e.calendar in busy_only else e.title
        print(f"{when:<20} [{e.calendar}] {title}")
    return 0


def cmd_simulate(args: argparse.Namespace, cfg: Config) -> int:
    """この先 N 時間分を一覧表示する。"""
    start = window_of(datetime.now(cfg.timezone))[0]
    end = start + timedelta(hours=args.hours)
    events = get_events(cfg, start, args.hours + 2, refresh=args.refresh)
    for c in collect(start, end, events, cfg, None):
        if args.all or not c.silent:
            print(describe(c))
    return 0


def cmd_say(args: argparse.Namespace, cfg: Config) -> int:
    player.play_now([tts.synthesize(args.text, cfg.tts)], cfg.player)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog=APP, description="Google カレンダー連動の時報・予定通知・カウントダウン")
    p.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG_PATH)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="この先 5 分間の分を鳴らす (スケジューラから 5 分ごとに呼ぶ)")
    r.add_argument("--dry-run", action="store_true", help="鳴らさずに計画だけ表示")
    r.add_argument("--all", action="store_true", help="鳴らさないものも表示")
    r.add_argument("--at", help="この時刻に起動したとして判定する (例: 2026-09-28T13:54)")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("demo", help="時報・予定通知・カウントダウンを間を詰めて今すぐ鳴らす")
    d.add_argument("--sound-only", action="store_true", help="予定中 (音のみ) の場合を鳴らす")
    d.add_argument("--sounds", action="store_true", help="使っている音を説明付きで 1 つずつ鳴らす")
    d.set_defaults(func=cmd_demo)

    e = sub.add_parser("events", help="予定一覧を表示")
    e.add_argument("--hours", type=float, default=24)
    e.add_argument("--refresh", action="store_true", help="キャッシュを無視して取得")
    e.set_defaults(func=cmd_events)

    s = sub.add_parser("simulate", help="この先の時報・予定通知・カウントダウンを一覧表示")
    s.add_argument("--hours", type=int, default=24)
    s.add_argument("--all", action="store_true", help="鳴らさないものも表示")
    s.add_argument("--refresh", action="store_true")
    s.set_defaults(func=cmd_simulate)

    k = sub.add_parser("countdown", help="指定時刻に向けてカウントダウンする")
    k.add_argument("time", nargs="?", help="15:30 / 1530 (今日、過ぎていれば明日) / +45 (45 分後)")
    k.add_argument("--label", help="予定名 (読み上げる)")
    k.add_argument("--offsets", help="countdown.cues のうち何分前だけ鳴らすか (例: 30,10,5)")
    k.add_argument("--list", action="store_true", help="登録済みの一覧")
    k.add_argument("--cancel", nargs="+", metavar="ID", help="取り消す (all で全て)")
    k.set_defaults(func=cmd_countdown)

    kp = sub.add_parser("countdown-play")  # 内部用
    kp.add_argument("id")
    kp.add_argument("until")
    kp.set_defaults(func=cmd_countdown_play)

    n = sub.add_parser("dnd", help="Windows の応答不可を確認・切り替える (動作確認用)")
    n.add_argument("action", choices=["status", "on", "off"])
    n.set_defaults(func=cmd_dnd)

    y = sub.add_parser("say", help="任意のテキストを喋る (音声確認用)")
    y.add_argument("text")
    y.set_defaults(func=cmd_say)

    args = p.parse_args(argv)
    setup_logging(args.verbose)
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        print(f"設定ファイルがありません: {args.config}\nconfig.example.yaml をコピーしてください。", file=sys.stderr)
        return 2
    try:
        return args.func(args, cfg)
    except Exception:
        log.exception("失敗しました")
        return 1


if __name__ == "__main__":
    sys.exit(main())
