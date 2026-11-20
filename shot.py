#!/usr/bin/env python3
"""Render a short video clip ("shot") of the game from a plain description, into Shots/.

    python shot.py "Danny's special move"           # -> Shots/dannys-special-move.mp4
    python shot.py "Tonian fighting Doro" "title screen" "Kengore's lasers"   # one clip each
    python shot.py "Doro doing his specials" -o ~/Desktop/doro.mp4 --size 1920x1080

What it can show:

    title screen                        the splash video, to its end
    high scores                         the top 10 board
    select screen                       the character select screen, browsing a few fighters
    Tonian fighting Danny               a real match, both sides played by the hard AI (from the round
                                        intro; "vs", "versus", "against" work too)
    Tonian vs Danny in Engineering      ... in a chosen arena
    Danny's special move                his first special ("special moves" / "specials": all of them)
    Danny doing Wrangle against Doro    one special by (part of) its name, on a chosen opponent
    Tonian's hurricane kick             the same
    Danny doing a combo breaker         the other fighter combos Danny, who breaks out of it
    Doro doing a combo                  punch, punch, kick chains on a standing opponent

Move shots start with the fight already under way (no round intro) and end a moment after the move.
Add "for 12 seconds" (or "for 12s") to set a shot's length, or for a move how long to keep watching
after it. Fighter, arena and special names are matched loosely ("kengore", "Tonian's"). Without
"against <fighter>" the opponent is the first other fighter alphabetically, so the same words always
make the same setup. --caption shows the description on the clip.

How: it starts the game server on a spare port (logged in as the guest test user; nothing is saved to
the high scores) and opens the game in Chrome without a window (Playwright). The page runs on a clock
this script controls, so the clip is rendered frame by frame, every frame exactly 1/60 s of game time
however slow the machine (recording the screen live only manages ~20 fps on an Intel Mac). The fighters
are scripted through the game's own Match. The sound is logged as it's triggered (effects, announcer,
music, video soundtracks) and mixed afterwards from the same files, and ffmpeg (from the imageio-ffmpeg
package) puts picture and sound together as an H.264/AAC MP4.

Rendering takes several times longer than the clip: about 11 frames a second on an Intel i9, so 10
seconds of 60 fps video takes about a minute (--fps 30 halves that).

Needs: pip install playwright imageio-ffmpeg (in requirements.txt), and Google Chrome installed (or
`playwright install chromium`).
"""

import argparse
import asyncio
import base64
import difflib
import json
import re
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent

SHOTS = ROOT / "Shots"

# Shot lengths (seconds) when the description doesn't say; for a move, how long to watch after it.
DEFAULT_SECONDS = {"title": 60, "hiscores": 6, "select": 8, "fight": 15, "breaker": 2.5, "combo": 5, "specials": 1}


@dataclass
class Scene:
    kind: str                 # title, hiscores, select, fight, breaker, combo, specials
    text: str                 # the line as written (the caption)
    seconds: float | None = None
    player: str | None = None     # slugs
    opponent: str | None = None
    arena: str | None = None
    special: str | None = None    # part of a special's name, or None for all of them


# ------------------------------------------------------------------ reading the script

class ScriptError(Exception):
    pass


def norm(s):
    s = re.sub(r"'s\b", "", s.lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def match_name(text, items, what):
    """items: [(slug, name)] -> the slug whose name or slug best matches text."""
    want = norm(text)
    keys = {}
    for slug, name in items:
        keys[norm(name)] = slug
        keys[norm(slug)] = slug
    if want in keys:
        return keys[want]
    starts = {keys[k] for k in keys if k.startswith(want) or want.startswith(k)}
    if len(starts) == 1:
        return starts.pop()
    close = difflib.get_close_matches(want, list(keys), n=1, cutoff=0.6)
    if close:
        return keys[close[0]]
    names = ", ".join(sorted({n for _, n in items}))
    raise ScriptError(f'no {what} called "{text}" (there are: {names})')


def parse_line(line, chars, arenas):
    text = line.strip()
    s = text.rstrip(".!")
    seconds = None
    # "... for 12 seconds", "... for 12s", "... (12s)"
    m = re.search(r"\s*(?:\bfor\s+(\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)|\((\d+(?:\.\d+)?)\s*(?:s|secs?|seconds?)\))$", s, re.I)
    if m:
        seconds, s = float(m.group(1) or m.group(2)), s[:m.start()].strip()
    caption = s
    low = norm(s)

    if low in ("title", "title screen", "splash", "splash screen", "intro"):
        return Scene("title", caption, seconds)
    if low in ("high scores", "hiscores", "high score", "high score board", "leaderboard", "top 10", "scores"):
        return Scene("hiscores", caption, seconds)
    if low in ("select", "select screen", "character select", "character select screen", "menu", "main menu",
               "choosing a fighter", "selection screen"):
        return Scene("select", caption, seconds)

    # "... in <arena>" (only when it names an arena)
    arena = None
    m = re.search(r"\s+(?:in|at)\s+(?:the\s+)?(.+?)(?:\s+arena)?$", s, re.I)
    if m:
        try:
            arena = match_name(m.group(1), arenas, "arena")
            s = s[:m.start()].strip()
        except ScriptError:
            pass

    # "<fighter> doing <move> [against <fighter>]", or "<fighter>'s <move> [against <fighter>]"
    against = r"(?:\s+(?:on|against|to|versus|vs\.?)\s+(.+))?$"
    m = (re.match(r"^(.+?)\s+(?:doing|does|performing|using|uses|showing off|showing|pulling off)\s+"
                  r"(?:a |an |the |his |her |their |its |some |all |all of |all his |all her |all their )?(.+?)" + against, s, re.I)
         or re.match(r"^(.+?)'s\s+(.+?)" + against, s, re.I))
    if m:
        player = match_name(m.group(1), chars, "fighter")
        opponent = match_name(m.group(3), chars, "fighter") if m.group(3) else None
        move = norm(m.group(2))
        if move in ("combo breaker", "combo breakers", "breaker", "combobreaker"):
            kind, special = "breaker", None
        elif move in ("combo", "combos", "hit combo", "chain"):
            kind, special = "combo", None
        elif move in ("specials", "special moves", "moves", "signature moves"):
            kind, special = "specials", None
        elif move in ("special", "special move", "signature move", "move"):
            kind, special = "specials", "#first"
        else:
            kind, special = "specials", move
        if opponent is None:  # the first other fighter, so the same script makes the same video
            opponent = next(slug for slug, _ in chars if slug != player)
        return Scene(kind, caption, seconds, player, opponent, arena, special)

    m = re.match(r"^(.+?)\s+(?:fighting|fights|vs\.?|versus|against|battling)\s+(.+)$", s, re.I)
    if m:
        return Scene("fight", caption, seconds, match_name(m.group(1), chars, "fighter"),
                     match_name(m.group(2), chars, "fighter"), arena)

    raise ScriptError(
        f'don\'t know how to show "{text}". Try: title screen · high scores · select screen · '
        '<fighter> fighting <fighter> [in <arena>] · <fighter>\'s special move / specials / <special name> · '
        '<fighter> doing a combo breaker / a combo [against <fighter>] · ... for <N> seconds')


# ------------------------------------------------------------------ the game server

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class GameServer:
    def __init__(self, log_path):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = open(log_path, "w")
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--port", str(self.port), "--dev-user", "guest"],
            cwd=ROOT, stdout=self.log, stderr=subprocess.STDOUT)

    def wait(self, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"the game server stopped (see {self.log.name})")
            try:
                urllib.request.urlopen(self.url + "/api/me", timeout=2)
                return
            except Exception:
                time.sleep(0.3)
        raise RuntimeError("the game server didn't start in time")

    def get(self, path):
        with urllib.request.urlopen(self.url + path, timeout=120) as r:
            return json.load(r)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


# ------------------------------------------------------------------ in the page

# Installed before the game's own scripts: the page runs on a clock shot.py moves forward one video frame
# at a time (__clock.step). Timers, animation frames, performance.now and Date.now, CSS animations and
# video playback all follow it, so every frame is exactly 1/fps of game time however long it takes to
# draw and capture. Sound can't be captured like that, so it's logged instead (__clock.log: which file,
# when) and mixed afterwards from the same files.
CLOCK_JS = r"""
(() => {
  const real = { setTimeout: window.setTimeout.bind(window), dateNow: Date.now, now: performance.now.bind(performance) };
  let vt = 0, logFrom = null;
  const t0 = real.dateNow(), timers = new Map(), media = new Map(), log = [];
  let seq = 1, rafs = [];
  const note = e => { if (logFrom !== null) log.push({ t: (vt - logFrom) / 1000, ...e }); };

  performance.now = () => vt;
  Date.now = () => t0 + vt;
  window.setTimeout = (fn, ms = 0, ...a) => { const id = seq++; timers.set(id, { at: vt + (+ms || 0), fn, a }); return id; };
  window.setInterval = (fn, ms = 0, ...a) => {
    const id = seq++; timers.set(id, { at: vt + Math.max(1, +ms || 0), every: Math.max(1, +ms || 0), fn, a }); return id;
  };
  window.clearTimeout = window.clearInterval = id => { timers.delete(id); };
  window.requestAnimationFrame = fn => { const id = seq++; rafs.push({ id, fn }); return id; };
  window.cancelAnimationFrame = id => { rafs = rafs.filter(r => r.id !== id); };

  // A real task boundary, so promise chains a timer started can run on before the next timer.
  const ch = new MessageChannel(), waiting = [];
  ch.port1.onmessage = () => waiting.shift()?.();
  const yieldTask = () => new Promise(r => { waiting.push(r); ch.port2.postMessage(0); });

  // Media never really plays: its position is set from the clock each frame, and its sound is logged.
  const P = HTMLMediaElement.prototype, realPause = P.pause;
  P.play = function () {
    const v = this.__v ||= { id: seq++ };
    if (!v.playing) {
      Object.assign(v, { playing: true, startVT: vt, startPos: this.currentTime || 0 });
      media.set(v.id, this);
      note({ kind: "media", id: v.id, url: this.src || this.currentSrc, offset: v.startPos, loop: this.loop,
             volume: this.muted ? 0 : this.volume });
    }
    realPause.call(this);
    return Promise.resolve();
  };
  P.pause = function () {
    const v = this.__v;
    if (v?.playing) { v.playing = false; media.delete(v.id); note({ kind: "media_stop", id: v.id }); }
    return realPause.call(this);
  };

  async function syncMedia() {
    const seeks = [];
    for (const el of [...media.values()]) {
      const v = el.__v, d = el.duration;
      if (!(d > 0) || el.readyState < 1) continue;
      if (el.isConnected && !el.getClientRects().length) continue;  // on the page but hidden (a canvas-drawn one isn't on it)
      let pos = v.startPos + (vt - v.startVT) / 1000;
      if (pos >= d) {
        if (el.loop) pos %= d;
        else { el.pause(); el.dispatchEvent(new Event("ended")); continue; }
      }
      if (Math.abs(el.currentTime - pos) < 0.004) continue;
      seeks.push(new Promise(r => { el.addEventListener("seeked", r, { once: true }); real.setTimeout(r, 1500); }));
      el.currentTime = pos;
    }
    await Promise.all(seeks);
  }

  // CSS animations and transitions: held, and moved on by the clock.
  function syncAnimations(ms) {
    getComputedStyle(document.documentElement).opacity;  // start any the last frame's changes made
    for (const a of document.getAnimations()) {
      if (!a.__v) { a.__v = true; a.pause(); a.currentTime = 0; continue; }
      a.currentTime = (a.currentTime || 0) + ms;
    }
  }

  window.__clock = {
    now: () => vt,
    realNow: real.now,
    log,
    // A fresh log from now, opening with what's already playing (from where it's got to).
    startLog() {
      log.length = 0; logFrom = vt;
      for (const el of media.values()) {
        const v = el.__v;
        note({ kind: "media", id: v.id, url: el.src || el.currentSrc, offset: v.startPos + (vt - v.startVT) / 1000,
               loop: el.loop, volume: el.muted ? 0 : el.volume });
      }
    },
    note,
    async step(ms) {
      const target = vt + ms;
      for (;;) {
        let next = null;
        for (const [id, t] of timers) if (t.at <= target && (!next || t.at < next[1].at)) next = [id, t];
        if (!next) break;
        const [id, t] = next;
        vt = Math.max(vt, t.at);
        if (t.every) t.at += t.every; else timers.delete(id);
        try { typeof t.fn === "function" ? t.fn(...t.a) : (0, eval)(t.fn); } catch (e) { console.error(e); }
        await yieldTask();
      }
      vt = target;
      await yieldTask();
      syncAnimations(ms);
      await syncMedia();
      const due = rafs; rafs = [];
      for (const r of due) { try { r.fn(vt); } catch (e) { console.error(e); } }
      await yieldTask();
      syncAnimations(0);
    },
  };
})();
"""

# Staging helpers loaded into the game page. Each scene drives the game's own objects: matches are
# real Match objects whose two sides are scripted (see the Match's input and ai), never saved as scores.
DEMO_JS = r"""
window.demo = (() => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const until = async (cond, ms, step = 20) => {
    const end = performance.now() + ms;
    while (performance.now() < end) { if (cond()) return true; await sleep(step); }
    return false;
  };
  const key = k => window.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true }));
  const active = id => $(id).classList.contains("active");

  // ---------------------------------------------------------------- set up
  const css = document.createElement("style");
  css.textContent = `
    * { cursor: none !important; scroll-behavior: auto !important; }
    #demo-caption { position: fixed; left: 0; right: 0; bottom: 5%; z-index: 50; text-align: center;
      font: 22px/1.4 "Press Start 2P", monospace; color: #ffd23f; pointer-events: none;
      text-shadow: 3px 0 #000, -3px 0 #000, 0 3px #000, 0 -3px #000, 3px 3px #000, -3px -3px #000, 3px -3px #000, -3px 3px #000;
      opacity: 0; transition: opacity 0.4s; padding: 0 5%; }
    #demo-caption.on { opacity: 1; }`;
  document.head.append(css);
  const cap = document.createElement("div");
  cap.id = "demo-caption";
  document.body.append(cap);
  // The fight fills the window as in full screen; no attract loop to interrupt a scene.
  window.isFullscreen = () => true;
  window.armIdle = () => {};
  fitCanvas();

  // Sound: logged for shot.py's mix instead of played (see CLOCK_JS).
  sound.play = function (name, { x = null } = {}) {
    if (name === "laser" && !this.has(name)) return __clock.note({ kind: "laser" });
    const urls = this.files[name];
    if (!urls?.length) return;
    const pan = x === null || this.centerX === null ? 0 : Math.max(-1, Math.min(1, (x - this.centerX) / 160)) * 0.6;
    __clock.note({ kind: "sfx", name, url: urls[Math.floor(Math.random() * urls.length)], pan });
  };
  music.play = function (src) {
    if (src && this.audio && this.src === src) return;
    this.stop();
    if (!src) return;
    this.src = src; this.audio = {};
    __clock.note({ kind: "music", url: new URL(src, location.href).href, volume: this.muted ? 0 : MUSIC_VOLUME });
  };
  music.stop = function () {
    if (this.audio) __clock.note({ kind: "music_stop" });
    this.audio = null; this.src = null;
  };
  music.duck = () => {};  // the mix ducks the music under the announcer itself

  function caption(text, ms = 2800) {
    if (!text) return;
    cap.textContent = text.toUpperCase();
    cap.classList.add("on");
    clearTimeout(cap.timer);
    cap.timer = setTimeout(() => cap.classList.remove("on"), ms);
  }

  // Leave the splash and the high scores (they'd otherwise move on by themselves mid-scene).
  async function settle() {
    for (let i = 0; i < 3 && (active("splash") || active("hiscores")); i++) { key("Escape"); await sleep(20); }
  }

  function endMatch() {
    const m = app.match;
    if (m?.running) m.stop();
    app.match = null;
  }

  // ---------------------------------------------------------------- matches
  const keepAlive = f => { if (f.health < f.stats.health * 0.35) f.health = f.trail = f.stats.health; };

  // A real match whose sides are driven by functions: m.drive.p1() and m.drive.p2(opp) return the
  // same per-tick input a player or the AI gives (move, jump, crouch, attack, special, breaker).
  async function newMatch(player, opponent, arenaSlug) {
    const [pc, oc] = await Promise.all([getCharacter(player), getCharacter(opponent)]);
    const a = app.arenas.find(x => x.slug === arenaSlug) || arenaFor(opponent);
    const img = await loadArena(a);
    await document.fonts.ready;
    endMatch();
    show("fight");
    const m = new Match({ player: pc, opponent: oc, arena: a, arenaImg: img, difficulty: "hard",
                          onEnd: () => { m.over = true; } });
    app.match = m;
    m.start();
    m.input.detach();
    const ai2 = m.ai;
    m.drive = { p1: () => ({}), p2: opp => ai2.input(opp) };
    m.input = { read: () => m.drive.p1(), consume: () => ({}), attach() {}, detach() {} };
    m.ai = { input: opp => m.drive.p2(opp) };
    fitCanvas();
    return m;
  }
  const live = m => until(() => m.phase === "fight" || m.over, 15000);

  async function fight({ player, opponent, arena, seconds }) {
    const m = await newMatch(player, opponent, arena);
    const ai1 = new AI(m.p1, "hard");
    m.drive.p1 = () => ai1.input(m.p2);
    await until(() => m.over, seconds * 1000);
  }

  // The opponent walks in and chains punches and kicks; once it's a 3-hit combo the player breaks it.
  async function breaker({ player, opponent, arena, seconds }) {
    const m = await newMatch(player, opponent, arena);
    const ai1 = new AI(m.p1, "hard"), ai2 = new AI(m.p2, "hard");
    let broke = false, n = 0;
    m.drive.p1 = () => {
      keepAlive(m.p1);
      if (broke) return ai1.input(m.p2);
      if (m.p1.canBreak() && m.p2.combo >= 3) { broke = true; return { breaker: true }; }
      return {};
    };
    m.drive.p2 = opp => {
      const f = m.p2;
      keepAlive(f);
      if (broke) return ai2.input(opp);
      const d = opp.x - f.x;
      if (Math.abs(d) > 50) return { move: Math.sign(d) };
      return f.canAct ? { attack: ++n % 3 === 0 ? "kick" : "punch" } : {};
    };
    await live(m); cue();
    if (!await until(() => broke, 20000)) throw new Error("the combo breaker never came up");
    await sleep(seconds * 1000);
  }

  // Walk up to a standing opponent and chain punch, punch, kick.
  async function combo({ player, opponent, arena, seconds }) {
    const m = await newMatch(player, opponent, arena);
    let n = 0;
    m.drive.p2 = () => { keepAlive(m.p2); return {}; };
    m.drive.p1 = () => {
      const f = m.p1, d = m.p2.x - f.x;
      keepAlive(f);
      if (Math.abs(d) > 48) return { move: Math.sign(d) };
      return f.canAct ? { attack: ++n % 3 === 0 ? "kick" : "punch" } : {};
    };
    await live(m); cue();
    await sleep(seconds * 1000);
  }

  // Each special in turn (or the one whose name best matches), on a standing opponent.
  async function specials({ player, opponent, arena, seconds, special }) {
    const m = await newMatch(player, opponent, arena);
    let list = m.p1.char.specials || [];
    if (special === "#first") list = list.slice(0, 1);
    else if (special) {
      const words = special.split(" ");
      const score = sp => {
        const name = `${sp.name || ""} ${sp.id} ${sp.effect || ""}`.toLowerCase();
        return words.filter(w => name.includes(w)).length;
      };
      const best = Math.max(0, ...list.map(score));
      if (!best) throw new Error(`${m.p1.char.name} has no special like "${special}" (has: ${list.map(s => s.name).join(", ")})`);
      list = [list.find(sp => score(sp) === best)];
    }
    if (!list.length) throw new Error(`${m.p1.char.name} has no special moves`);
    let i = 0, phase = "approach", since = performance.now();
    const go = p => { phase = p; since = performance.now(); };
    m.drive.p2 = () => { keepAlive(m.p2); return {}; };
    m.drive.p1 = () => {
      const f = m.p1, d = m.p2.x - f.x, waited = performance.now() - since;
      keepAlive(f);
      f.cooldown = 0; f.cooldowns = {};
      switch (phase) {
        case "approach":
          if (Math.abs(d) > 90 && waited < 3000) return { move: Math.sign(d) };
          if (f.canAct) go("start");
          return {};
        case "start":
          if (f.state === "special") { if (list.length > 1) caption(list[i].name, 2200); go("doing"); return {}; }
          if (waited > 1500) { go("rest"); return {}; }  // it wouldn't go: on to the next
          return f.canAct ? { special: list[i] } : {};
        case "doing":
          if ((f.state !== "special" && f.canAct) || waited > 9000) go("rest");
          return {};
        case "rest":
          if (waited > 1300) { i++; go(i < list.length ? "approach" : "done"); }
          return {};
      }
      return {};
    };
    await live(m); cue();
    await until(() => phase === "done", 90000);
    await sleep(seconds * 1000);
  }

  // ---------------------------------------------------------------- menus
  async function title({ seconds }) {
    endMatch();
    music.stop();
    const v = $("splash-video");
    v.muted = false;
    if (v.readyState < 1) await new Promise(r => { v.addEventListener("loadedmetadata", r, { once: true }); v.load(); });
    v.currentTime = 0;
    show("splash");
    runSplash();
    await until(() => !active("splash"), seconds * 1000);
    v.pause();
  }

  async function hiscores({ seconds }) {
    endMatch();
    showHighScores();
    await sleep(seconds * 1000);
  }

  async function select({ seconds }) {
    endMatch();
    showMenu();
    window.scrollTo(0, 0);
    const end = performance.now() + seconds * 1000;
    const cards = [...$("player-grid").children].filter(c => c.classList.contains("card")).slice(0, 4)
      .concat([...$("opponent-grid").children].filter(c => c.classList.contains("card") && !c.hidden).slice(1, 4));
    await sleep(900);
    for (const c of cards) {
      if (performance.now() > end - 1500) break;
      c.scrollIntoView({ block: "nearest" });
      c.click();
      await sleep(900);
    }
    $("fight-btn").scrollIntoView({ block: "center" });
    await sleep(Math.max(0, end - performance.now()));
  }

  // ---------------------------------------------------------------- running a task
  // shot.py starts one with run() and steps the clock until it's done (state.done) or failed (state.error).
  // A shot is captured from its cue: at once for the menus and fights, once the fight is under way
  // for a move. The sound log starts there too.
  const tasks = { settle, title, hiscores, select, fight, breaker, combo, specials };
  const state = { done: true, error: null, cued: false };
  let showCaption = null;
  function cue() {
    if (state.cued) return;
    state.cued = true;
    __clock.startLog();
    if (music.audio && music.src)  // already playing: the mix starts it here
      __clock.note({ kind: "music", url: new URL(music.src, location.href).href, volume: music.muted ? 0 : MUSIC_VOLUME });
    if (showCaption) caption(showCaption);
  }
  function run(kind, scene = {}, captions = false) {
    Object.assign(state, { done: false, error: null, cued: false });
    showCaption = captions && scene.text;
    if (!["breaker", "combo", "specials"].includes(kind)) cue();
    tasks[kind](scene).then(() => { cue(); state.done = true; },
                            e => { state.error = String(e?.message || e); state.done = true; });
  }

  return { run, state, endMatch };
})();
"""


async def record(server, shots, size, fps, captions, headed):
    """Renders each (scene, picture_path) shot (picture only) and returns each one's sound log."""
    from playwright.async_api import async_playwright
    import imageio_ffmpeg

    frame_ms = 1000 / fps
    logs = []
    async with async_playwright() as p:
        opts = dict(headless=not headed, args=[f"--window-size={size[0]},{size[1] + 120}"])
        try:
            browser = await p.chromium.launch(channel="chrome", **opts)
        except Exception:
            browser = await p.chromium.launch(**opts)  # Playwright's own Chromium (playwright install chromium)
        try:
            page = await browser.new_page(viewport={"width": size[0], "height": size[1]}, device_scale_factor=1)
            page.on("pageerror", lambda e: print(f"  page error: {e}", file=sys.stderr))
            await page.add_init_script(CLOCK_JS)
            await page.goto(server.url + "/")

            async def tick():
                await page.evaluate("ms => __clock.step(ms)", frame_ms)

            # Loading: keep the clock going (the page's own timers wait on it) until the game is ready.
            for _ in range(3000):
                if await page.evaluate("typeof app !== 'undefined' && !!app.characters?.length && !!app.arenas?.length"):
                    break
                await tick()
                await asyncio.sleep(0.02)
            else:
                raise RuntimeError("the game page didn't load")
            await page.evaluate("document.fonts.ready")
            await page.evaluate(DEMO_JS)
            cdp = await page.context.new_cdp_session(page)

            async def run(kind, scene=None, enc=None, limit_s=600):
                """Runs a task; while enc is given, each frame from the cue on goes to it."""
                async def frame():  # straight from Chrome: faster than page.screenshot
                    shot = await cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 94, "optimizeForSpeed": True})
                    enc.stdin.write(base64.b64decode(shot["data"]))

                await page.evaluate("([k, s, c]) => demo.run(k, s, c)", [kind, scene or {}, captions])
                steps = frames = 0
                while True:
                    await tick()
                    steps += 1
                    st = await page.evaluate("demo.state")
                    if st["error"]:
                        raise RuntimeError(f"{scene['text'] if scene else kind}: {st['error']}")
                    if enc and st["cued"]:
                        await frame()
                        frames += 1
                    if st["done"]:
                        break
                    if steps > limit_s * fps:
                        raise RuntimeError(f"{kind} ran over {limit_s} seconds")
                if enc:
                    for _ in range(fps // 2):  # a moment to end on
                        await tick()
                        await frame()
                        frames += 1
                return frames

            await run("settle")
            for i, (sc, picture) in enumerate(shots, 1):
                await page.evaluate("demo.endMatch(); music.stop()")
                seconds = sc.seconds if sc.seconds is not None else DEFAULT_SECONDS[sc.kind]
                data = {"text": sc.text, "seconds": seconds, "player": sc.player, "opponent": sc.opponent,
                        "arena": sc.arena, "special": sc.special}
                enc = subprocess.Popen(
                    [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "image2pipe",
                     "-framerate", str(fps), "-i", "-",
                     "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2:in_range=pc:out_range=tv,format=yuv420p",
                     "-c:v", "libx264", "-preset", "medium", "-crf", "16", str(picture)], stdin=subprocess.PIPE)
                t = time.time()
                print(f"  {sc.text}", end="", flush=True)
                try:
                    frames = await run(sc.kind, data, enc)
                finally:
                    enc.stdin.close()
                    enc.wait()
                print(f": {frames / fps:.1f}s ({time.time() - t:.0f}s to render)")
                logs.append(await page.evaluate("__clock.log"))
        finally:
            await browser.close()
    return logs


# ------------------------------------------------------------------ the soundtrack

RATE = 48000
SFX_VOLUME = 0.45      # as in static/sound.js
DUCKED = 0.3           # the music's level under an announcer line (music.duck)


def decode(url, cache={}):
    """Any sound or video file's audio -> float32 stereo samples at RATE (empty if it has none)."""
    import imageio_ffmpeg
    import numpy as np
    if url not in cache:
        r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", url, "-vn", "-f", "f32le",
                            "-ac", "2", "-ar", str(RATE), "-"], capture_output=True)
        cache[url] = np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, 2) if r.returncode == 0 else np.zeros((0, 2), np.float32)
    return cache[url]


def laser():
    """static/sound.js's synthesized laser: a short falling square-wave "pew"."""
    import numpy as np
    n = int(0.2 * RATE)
    t = np.arange(n) / RATE
    freq = 1500 * (240 / 1500) ** np.minimum(t / 0.16, 1)
    wave = np.sign(np.sin(2 * np.pi * np.cumsum(freq) / RATE))
    env = np.where(t < 0.01, 0.0001 * (0.22 / 0.0001) ** (t / 0.01), 0.22 * (0.0001 / 0.22) ** np.minimum((t - 0.01) / 0.17, 1))
    return np.stack([wave * env] * 2, axis=1).astype(np.float32)


def mix(log, seconds, base_url):
    """The game's sounds, music and video soundtracks at the times the log says -> stereo samples."""
    import numpy as np
    total = int(seconds * RATE)
    out = np.zeros((total, 2), np.float32)
    url = lambda u: u if u.startswith("http") else base_url + u

    def add(samples, at, gain=1.0, pan=0.0, until=None, loop=False, offset=0.0, into=None):
        start = int(at * RATE)
        if start >= total or not len(samples) or gain == 0:
            return
        end = total if until is None else min(total, int(until * RATE))
        if loop:
            first = samples[int(offset * RATE) % len(samples):]
            reps = int(np.ceil(max(0, end - start - len(first)) / len(samples))) + 1
            samples = np.concatenate([first] + [samples] * reps)
        else:
            samples = samples[int(offset * RATE):]
        seg = samples[:max(0, end - start)]
        if pan:
            seg = seg * np.array([min(1, 1 - pan), min(1, 1 + pan)], np.float32)
        (out if into is None else into)[start:start + len(seg)] += seg * gain

    # The announcer's lines duck the music.
    ducks = [(e["t"], e["t"] + len(decode(url(e["url"]))) / RATE) for e in log if e["kind"] == "sfx" and e["name"].startswith("vo_")]
    music_gain = np.ones(total, np.float32)
    for a, b in ducks:
        music_gain[int(a * RATE):int(b * RATE)] = DUCKED

    music = np.zeros_like(out)
    playing, music_on = {}, None
    for e in log + [{"kind": "end", "t": seconds}]:
        k = e["kind"]
        if k in ("music", "music_stop", "end") and music_on:
            start, src, vol = music_on
            add(decode(url(src)), start, vol, until=e["t"], loop=True, into=music)
            music_on = None
        if k == "music":
            music_on = (e["t"], e["url"], e["volume"])
        elif k == "media":
            playing[e["id"]] = e
        elif k in ("media_stop", "end"):
            for m in ([playing.pop(e["id"], None)] if k == "media_stop" else list(playing.values())):
                if m:
                    add(decode(url(m["url"])), m["t"], m["volume"], until=e["t"], loop=m["loop"], offset=m["offset"])
        elif k == "sfx":
            add(decode(url(e["url"])), e["t"], SFX_VOLUME, e["pan"])
        elif k == "laser":
            add(laser(), e["t"], SFX_VOLUME)
    out += music * music_gain[:, None]
    peak = float(np.abs(out).max()) if total else 0
    if peak > 0.98:  # a busy moment would clip: bring the whole track down to fit
        out *= 0.98 / peak
    return out


def mux(video, audio, out, fps):
    import imageio_ffmpeg
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(video),
                    "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", str(audio), "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", str(out)],
                   check=True)


def video_seconds(path):
    import imageio_ffmpeg
    r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path), "-map", "0:v", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"time=(\d+):(\d+):([\d.]+)", r.stderr)
    h, mnt, s = m[-1]
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def shot_name(text):
    return re.sub(r"[^a-z0-9]+", "-", re.sub(r"'s\b", "s", text.lower())).strip("-")[:60] or "shot"


def free_path(path):
    """path, or path-2, path-3... so an earlier shot is never overwritten."""
    n, p = 2, path
    while p.exists():
        p, n = path.with_name(f"{path.stem}-{n}{path.suffix}"), n + 1
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("shots", nargs="+", metavar="description", help='what to show, e.g. "Danny\'s special move"')
    ap.add_argument("-o", "--out", help="the file to write (one shot only; default Shots/<description>.mp4)")
    ap.add_argument("--size", default="1280x720", help="video size, WIDTHxHEIGHT (default 1280x720)")
    ap.add_argument("--fps", type=int, default=60, help="frames per second (default 60)")
    ap.add_argument("--caption", action="store_true", help="show the description on the clip")
    ap.add_argument("--headed", action="store_true", help="show the Chrome window while rendering")
    args = ap.parse_args()
    if args.out and len(args.shots) > 1:
        ap.error("-o is for a single shot; several go to Shots/ under their own names")
    try:
        size = tuple(int(n) for n in args.size.lower().split("x"))
        assert len(size) == 2 and min(size) >= 320
    except (ValueError, AssertionError):
        ap.error("--size is WIDTHxHEIGHT, e.g. 1920x1080")

    SHOTS.mkdir(exist_ok=True)
    log_path = SHOTS / ".server.log"
    print("starting the game server...")
    server = GameServer(log_path)
    made = []
    try:
        server.wait()
        chars = [(c["slug"], c["name"]) for c in server.get("/api/characters")]
        arenas = [(a["slug"], a["name"]) for a in server.get("/api/arenas")]
        scenes, errors = [], []
        for text in args.shots:
            try:
                scenes.append(parse_line(text, chars, arenas))
            except ScriptError as e:
                errors.append(str(e))
        if errors:
            sys.exit("\n".join(errors))
        outs = []
        for sc in scenes:
            out = Path(args.out).expanduser() if args.out else free_path(SHOTS / f"{shot_name(sc.text)}.mp4")
            outs.append(out)
        shots = [(sc, out.with_name(out.stem + ".picture.mp4")) for sc, out in zip(scenes, outs)]
        print(f"rendering at {args.fps} fps:")
        logs = asyncio.run(record(server, shots, size, args.fps, args.caption, args.headed))
        for (sc, picture), log, out in zip(shots, logs, outs):
            sound = out.with_name(out.stem + ".sound.f32")
            seconds = video_seconds(picture)
            mix(log, seconds, server.url).tofile(sound)
            out.parent.mkdir(parents=True, exist_ok=True)
            mux(picture, sound, out, args.fps)
            picture.unlink(); sound.unlink()
            made.append((out, seconds))
    finally:
        server.stop()
        for f in SHOTS.glob("*.picture.mp4"):
            f.unlink()
        for f in SHOTS.glob("*.sound.f32"):
            f.unlink()
        log_path.unlink(missing_ok=True)
    for out, seconds in made:
        print(f"wrote {out} ({seconds:.1f} s)")


if __name__ == "__main__":
    main()
