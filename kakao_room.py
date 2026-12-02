#!/usr/bin/env python3
"""Make a KakaoTalk group chatroom from a Google Sheet of (name, KakaoTalk ID).

Steps it automates, in order:
  1. read the sheet (or a local CSV) and validate the IDs
  2. add each ID as a friend via KakaoTalk's "Add to Friends List" popover
  3. flag IDs that do not resolve (wrong ID, or the person disabled ID search)
  4. create a group chat with everyone that resolved, set the room name
  5. send the initial message

macOS only. It drives the KakaoTalk desktop app through the Accessibility API
(System Events via JXA), clicking the same UI you would by hand. No private
Kakao APIs are used. The terminal running this needs:
  System Settings > Privacy & Security > Accessibility  -> enable your terminal
plus the one-time "control System Events / KakaoTalk" Automation prompts.

Calibrated live against KakaoTalk 26.7.0 (English UI): the add-by-ID flow, its
found and not-found layouts, the room picker, the friend right-click menu, and
the Edit Info and delete dialogs (2026-10-05).

Program codes: `add` and `run` ask for a 3-4 letter code (MATH, GARD, ...) and
rename every NEWLY added friend to "<CODE> <name>". People who were already
friends are never renamed. Each new friend is also written to ledger.json, and
`cleanup --tag CODE` deletes exactly those friends after the program ends.

If a step cannot find its control it stops with an error and never guesses,
use `inspect dump` plus --debug dumps to extend the KW table.

Safe order for a first run:
  python3 kakao_room.py doctor
  python3 kakao_room.py check  --sheet <url>          (no KakaoTalk interaction)
  python3 kakao_room.py lookup --id <a-test-id>       (search only, adds nobody)
  python3 kakao_room.py run    --sheet <url> --room <name> --message <msg>
After the program is over:
  python3 kakao_room.py cleanup --tag MATH --dry-run   (list who would go)
  python3 kakao_room.py cleanup --tag MATH
"""

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

APP_NAME = "KakaoTalk"
HERE = Path(__file__).resolve().parent
REPORTS = HERE / "reports"
DEBUG_DIR = HERE / "debug"

NAME_KEYS = ["name", "이름", "성명", "성함"]
ID_KAKAO_KEYS = ["kakao", "카카오", "카톡"]
# a bare "id" header is only trusted as the KakaoTalk column as a whole word,
# and never when it is clearly a student or passport number
ID_WORD_RE = re.compile(r"(?<![a-z0-9])id(?![a-z0-9])")
ID_EXCLUDE_KEYS = ["student", "학번", "학생", "passport", "여권"]
ID_RE = re.compile(r"^[a-z0-9._-]{4,20}$")

# program code, 3-4 letters, put in front of the names of people this program
# adds so they can be found and removed after the program ends
TAG_RE = re.compile(r"^[A-Z]{3,4}$")
NAME_MAX = 20  # KakaoTalk's limit for a friend's custom name
LEDGER = HERE / "ledger.json"

# UI strings, English and Korean. Strings marked (calibrated) were read from
# the live app. If a flow cannot find a control on your KakaoTalk version,
# run `inspect dump` and add the exact string here.
KW = {
    # (calibrated) toolbar button on the Friends tab
    "add_friend": ["add to friends list", "add friend", "친구 추가", "친구추가"],
    # (calibrated) mode buttons at the bottom of the add-friend popover
    "by_id_tab_exact": ["id", "id로 추가", "아이디", "아이디로 추가"],
    # (calibrated) the ID field placeholder is "KakaoTalk ID"
    "id_field": ["id", "아이디"],
    # (calibrated) the add button title is "Add Friends"
    "add_btn": ["add friends", "add friend", "친구 추가", "친구추가"],
    "already": ["already a friend", "already added", "already registered",
                "already on your friends", "이미 친구", "이미 등록", "이미 추가"],
    "one_to_one": ["1:1 chat", "1:1 채팅", "1:1채팅", "채팅하기"],
    # (calibrated) "Unable to find 'x'" / "The ID does not exist or is
    # non-searchable."
    "not_found": ["unable to find", "non-searchable", "not exist",
                  "doesn't exist", "does not exist", "not found",
                  "couldn't find", "cannot find", "no results", "check the id",
                  "검색된 아이디가 없", "검색 결과가 없", "존재하지 않", "찾을 수 없",
                  "일치하는 아이디", "다시 확인", "가입되지 않"],
    "restricted": ["temporarily restricted", "too many", "try again later",
                   "일시적으로 제한", "제한되었", "이용이 제한", "잠시 후 다시", "너무 많"],
    # (calibrated) toolbar button on the Chats tab
    "new_chat": ["add chatroom", "새로운 채팅", "새 채팅", "new chat"],
    # (calibrated) chat type buttons in the Add chatroom popover
    "chat_type_normal": ["regular chat", "일반채팅", "일반 채팅", "normal chat"],
    # (calibrated) the member picker confirm is "Next"
    "picker_confirm": ["next", "ok", "create", "invite", "done", "다음", "확인",
                       "만들기", "초대", "완료"],
    "room_name": ["chatroom name", "chat name", "room name", "채팅방 이름",
                  "그룹채팅방 이름", "방 이름"],
    # (calibrated) menu item in the Chats menu
    "room_settings_menu": ["chatroom settings", "채팅방 설정"],
    "menu_chats_top": ["chats", "채팅"],
    # (calibrated) chat windows have a Send button
    "send_btn": ["send", "전송"],
    "locked": ["locked", "password", "lock mode", "잠금", "비밀번호"],
}

KEY_RETURN = 36
KEY_ESC = 53
KEY_CMD1 = 18
KEY_CMD2 = 19
KEY_A = 0
KEY_V = 9


class UIError(RuntimeError):
    pass


class UIPermissionError(UIError):
    pass


class RestrictedError(UIError):
    pass


# ---------------------------------------------------------------- JXA engine

JXA_SRC = '''
function run(argv) {
  const cmd = argv[0];
  const A = argv.length > 1 ? JSON.parse(argv[1]) : {};
  if (cmd === 'ping') return JSON.stringify('pong');
  const se = Application('System Events');
  const appName = A.app || 'KakaoTalk';
  const MAXN = A.maxNodes || 2500;
  const CHILDCAP = A.childCap || 40;

  function proc() {
    const ps = se.applicationProcesses.whose({ name: appName })();
    if (ps.length === 0) throw new Error('NOPROC ' + appName + ' is not running');
    return ps[0];
  }
  function attr(el, n) {
    try {
      const v = el.attributes.byName(n).value();
      return (v === undefined || v === null) ? '' : v;
    } catch (e) { return ''; }
  }
  function S(v) {
    if (v === undefined || v === null) return '';
    try { return String(v); } catch (e) { return ''; }
  }
  function info(el) {
    return {
      role: S(attr(el, 'AXRole')),
      sub: S(attr(el, 'AXSubrole')),
      title: S(attr(el, 'AXTitle')),
      value: S(attr(el, 'AXValue')).slice(0, 300),
      desc: S(attr(el, 'AXDescription')),
      help: S(attr(el, 'AXHelp')),
      ph: S(attr(el, 'AXPlaceholderValue'))
    };
  }
  function kids(el) { try { return el.uiElements(); } catch (e) { return []; } }
  function textOf(i) { return [i.title, i.value, i.desc, i.help, i.ph].join(' | '); }
  const NOKIDS = { AXStaticText: 1, AXImage: 1, AXMenuItem: 1 };
  function batchArr(coll, prop, n) {
    try {
      const a = coll[prop]();
      if (Array.isArray(a)) return a;
    } catch (e) {}
    return new Array(n).fill('');
  }
  // attributes are fetched one Apple Event per property per parent, not per
  // element, otherwise large windows take minutes
  function dumpFrom(rootEl, maxDepth, budget) {
    budget = budget || { n: 0 };
    if (!budget.cap) budget.cap = MAXN;
    const out = [];
    const rootInfo = info(rootEl);
    rootInfo.path = []; rootInfo.depth = 0;
    out.push(rootInfo);
    budget.n += 1;
    function rec(el, path, depth) {
      if (depth >= (maxDepth || 18) || budget.n >= budget.cap) return;
      let refs = [];
      try { refs = el.uiElements(); } catch (e) { return; }
      if (!refs.length) return;
      const coll = el.uiElements;
      const n = refs.length;
      const roles = batchArr(coll, 'role', n);
      const subs = batchArr(coll, 'subrole', n);
      const titles = batchArr(coll, 'title', n);
      const values = batchArr(coll, 'value', n);
      const descs = batchArr(coll, 'description', n);
      const helps = batchArr(coll, 'help', n);
      const cap = Math.min(n, CHILDCAP);
      const infos = [];
      for (let i = 0; i < cap; i++) {
        if (budget.n >= budget.cap) break;
        budget.n += 1;
        const inf = {
          role: S(roles[i]), sub: S(subs[i]), title: S(titles[i]),
          value: S(values[i]).slice(0, 300), desc: S(descs[i]),
          help: S(helps[i]), ph: '',
          path: path.concat(i), depth: depth + 1
        };
        if (inf.role === 'AXTextField' || inf.role === 'AXTextArea' ||
            inf.role === 'AXComboBox') {
          inf.ph = S(attr(refs[i], 'AXPlaceholderValue'));
        }
        out.push(inf);
        infos.push(inf);
      }
      for (let i = 0; i < infos.length; i++) {
        if (!NOKIDS[infos[i].role]) rec(refs[i], path.concat(i), depth + 1);
      }
    }
    rec(rootEl, [], 0);
    return out;
  }
  function windows() { return proc().windows(); }
  function resolveWin(spec) {
    const ws = windows();
    if (ws.length === 0) throw new Error('NOWIN no windows, is KakaoTalk unlocked and its main window open?');
    if (spec === undefined || spec === null || spec === 'front') return { w: ws[0], index: 0 };
    if (typeof spec === 'number') {
      if (spec < 0 || spec >= ws.length) throw new Error('NOWIN bad window index');
      return { w: ws[spec], index: spec };
    }
    const rx = new RegExp(spec.re, 'i');
    for (let i = 0; i < ws.length; i++) {
      if (rx.test(S(attr(ws[i], 'AXTitle')))) return { w: ws[i], index: i };
    }
    if (spec.titleOnly) throw new Error('NOWIN no window titled ' + spec.re);
    for (let i = 0; i < ws.length; i++) {
      const d = dumpFrom(ws[i], spec.depth || 10,
                         { n: 0, cap: spec.maxNodes || 400 });
      if (rx.test(d.map(textOf).join('\\n'))) return { w: ws[i], index: i };
    }
    throw new Error('NOWIN no window matching ' + spec.re);
  }
  function byPath(root, path) {
    let e = root;
    for (let i = 0; i < path.length; i++) {
      const cs = kids(e);
      if (path[i] >= cs.length) throw new Error('BADPATH stale element path');
      e = cs[path[i]];
    }
    return e;
  }
  function scopeOf(A) {
    const r = resolveWin(A.win);
    let root = r.w;
    if (A.root && A.root.length) root = byPath(r.w, A.root);
    return { w: r.w, root: root, index: r.index };
  }
  function matches(i, sel) {
    if (sel.roles && sel.roles.length && sel.roles.indexOf(i.role) < 0) return false;
    if (sel.re) {
      const rx = new RegExp(sel.re, 'i');
      const fields = sel.fields || ['title', 'value', 'desc', 'help', 'ph'];
      let hit = false;
      for (let k = 0; k < fields.length; k++) {
        if (rx.test(i[fields[k]])) { hit = true; break; }
      }
      if (!hit) return false;
    }
    return true;
  }
  function findIn(rootEl, sel) {
    sel = sel || {};
    return dumpFrom(rootEl, sel.depth || 18,
                    { n: 0, cap: sel.cap || MAXN }).filter(function (i) {
      return matches(i, sel);
    });
  }
  function center(el) {
    let p = attr(el, 'AXPosition');
    let z = attr(el, 'AXSize');
    if (p && p.x !== undefined) p = [p.x, p.y];
    if (z && z.width !== undefined) z = [z.width, z.height];
    if (!p || !z || p.length !== 2) return null;
    return [p[0] + z[0] / 2, p[1] + z[1] / 2];
  }
  function clickEl(el) {
    try { el.actions.byName('AXPress').perform(); return 'press'; } catch (e) {}
    try { se.click(el); return 'click'; } catch (e) {}
    const c = center(el);
    if (c) {
      try { se.click(null, { at: c }); return 'clickat'; } catch (e) {}
      try { se.click({ at: c }); return 'clickat2'; } catch (e) {}
    }
    throw new Error('CLICKFAIL could not click element');
  }
  function isPrefix(p, q) {
    if (p.length > q.length) return false;
    for (let i = 0; i < p.length; i++) if (p[i] !== q[i]) return false;
    return true;
  }
  function rowsWithText(root, rx, depth, cap) {
    // only text inside a real table row counts, a selected member's chip
    // carries the same text and clicking it would deselect them.
    // Returns one group per distinct row, with every matching static in it.
    const all = dumpFrom(root, depth || 12, { n: 0, cap: cap || 600 });
    const texts = all.filter(function (i) {
      return i.role === 'AXStaticText' && (rx.test(i.value) || rx.test(i.title));
    });
    const groups = {};
    const order = [];
    for (const h of texts) {
      let best = null;
      for (const i of all) {
        if ((i.role === 'AXRow' || i.role === 'AXCell' ||
             i.sub === 'AXTableRow') &&
            i.path.length < h.path.length && isPrefix(i.path, h.path)) {
          if (!best || i.path.length > best.path.length) best = i;
        }
      }
      if (!best) continue;
      const key = JSON.stringify(best.path);
      if (!groups[key]) { groups[key] = { row: best, hits: [] }; order.push(key); }
      groups[key].hits.push(h);
    }
    return order.map(function (k) { return groups[k]; });
  }
  function pickerCount(root) {
    const ents = dumpFrom(root, 2, { n: 0, cap: 120 });
    for (const e of ents) {
      if (e.role !== 'AXStaticText') continue;
      const t = e.value + ' ' + e.title;
      if (t.toLowerCase().indexOf('choose friends') >= 0 ||
          t.indexOf('대화상대') >= 0) {
        const m = t.match(/(\\d+)/);
        return m ? parseInt(m[1], 10) : 0;
      }
    }
    return null;
  }

  const out = (function () {
    switch (cmd) {
      case 'procs': {
        return se.applicationProcesses.name();
      }
      case 'raise': {
        proc().frontmost = true;
        return true;
      }
      case 'raise_win': {
        const { w } = resolveWin(A.win);
        try { w.actions.byName('AXRaise').perform(); } catch (e) {}
        try { w.attributes.byName('AXMain').value = true; } catch (e) {}
        proc().frontmost = true;
        return true;
      }
      case 'windows': {
        const ws = windows(); const r = [];
        for (let i = 0; i < ws.length; i++) {
          const inf = info(ws[i]); inf.index = i; r.push(inf);
        }
        return r;
      }
      case 'dump': {
        const { root } = scopeOf(A);
        return dumpFrom(root, A.depth);
      }
      case 'find': {
        const { root, index } = scopeOf(A);
        return { win: index, hits: findIn(root, A.sel || {}) };
      }
      case 'find_all': {
        const ws = windows(); const r = [];
        for (let i = 0; i < ws.length; i++) {
          const hits = findIn(ws[i], A.sel || {});
          if (hits.length) r.push({ win: i, title: S(attr(ws[i], 'AXTitle')), hits: hits });
        }
        return r;
      }
      case 'click': {
        const { root } = scopeOf(A);
        let el;
        if (A.path) {
          el = byPath(root, A.path);
        } else {
          const hits = findIn(root, A.sel || {});
          if (!hits.length) throw new Error('NOHIT nothing matched selector');
          el = byPath(root, hits[A.nth || 0].path);
        }
        return clickEl(el);
      }
      case 'setvalue': {
        const { root } = scopeOf(A);
        let el;
        if (A.path) {
          el = byPath(root, A.path);
        } else {
          const hits = findIn(root, A.sel || {});
          if (!hits.length) throw new Error('NOHIT nothing matched selector');
          el = byPath(root, hits[A.nth || 0].path);
        }
        try { el.attributes.byName('AXFocused').value = true; } catch (e) {}
        el.attributes.byName('AXValue').value = A.text;
        return info(el);
      }
      case 'key': {
        if (A.mods && A.mods.length) se.keyCode(A.code, { using: A.mods });
        else se.keyCode(A.code);
        return true;
      }
      case 'type': {
        se.keystroke(A.text);
        return true;
      }
      case 'menus': {
        const p = proc(); const r = [];
        let mb;
        try { mb = p.menuBars()[0]; } catch (e) { throw new Error('NOMENU no menu bar'); }
        const mbis = mb.menuBarItems();
        for (let i = 0; i < mbis.length; i++) {
          let top = ''; try { top = S(mbis[i].name()); } catch (e) {}
          let items = [];
          try { items = mbis[i].menus()[0].menuItems(); } catch (e) {}
          for (let j = 0; j < items.length; j++) {
            let nm = ''; try { nm = S(items[j].name()); } catch (e) {}
            if (nm) r.push([top, nm]);
            try {
              const subs = items[j].menus()[0].menuItems();
              for (let k = 0; k < subs.length; k++) {
                let sn = ''; try { sn = S(subs[k].name()); } catch (e) {}
                if (sn) r.push([top, nm + ' > ' + sn]);
              }
            } catch (e) {}
          }
        }
        return r;
      }
      case 'menu_click': {
        const p = proc();
        p.frontmost = true;
        delay(0.15);
        let mb;
        try { mb = p.menuBars()[0]; } catch (e) { throw new Error('NOMENU no menu bar'); }
        const mbis = mb.menuBarItems();
        const rxTop = new RegExp(A.top, 'i');
        const rxItem = new RegExp(A.item, 'i');
        for (let i = 0; i < mbis.length; i++) {
          let top = ''; try { top = S(mbis[i].name()); } catch (e) {}
          if (!rxTop.test(top)) continue;
          let items = [];
          try { items = mbis[i].menus()[0].menuItems(); } catch (e) {}
          for (let j = 0; j < items.length; j++) {
            let nm = ''; try { nm = S(items[j].name()); } catch (e) {}
            if (nm && rxItem.test(nm)) {
              clickEl(mbis[i]); delay(0.2); clickEl(items[j]); delay(0.1);
              return [top, nm];
            }
            try {
              const subs = items[j].menus()[0].menuItems();
              for (let k = 0; k < subs.length; k++) {
                let sn = ''; try { sn = S(subs[k].name()); } catch (e) {}
                if (sn && rxItem.test(sn)) {
                  clickEl(mbis[i]); delay(0.2); clickEl(items[j]); delay(0.2);
                  clickEl(subs[k]); delay(0.1);
                  return [top, nm + ' > ' + sn];
                }
              }
            } catch (e) {}
          }
        }
        throw new Error('NOMENU no menu item matching ' + A.item);
      }
      case 'click_row_with_text': {
        const { root } = scopeOf(A);
        const rx = new RegExp(A.re, 'i');
        const all = dumpFrom(root, A.depth || 18);
        const hit = all.find(function (i) {
          return i.role === 'AXStaticText' &&
                 (rx.test(i.value) || rx.test(i.title));
        });
        if (!hit) throw new Error('NOHIT no row text matching ' + A.re);
        function isPrefix(p, q) {
          if (p.length > q.length) return false;
          for (let i = 0; i < p.length; i++) if (p[i] !== q[i]) return false;
          return true;
        }
        let row = null;
        for (const i of all) {
          if ((i.role === 'AXRow' || i.role === 'AXCell' ||
               i.sub === 'AXTableRow') &&
              i.path.length < hit.path.length && isPrefix(i.path, hit.path)) {
            if (!row || i.path.length > row.path.length) row = i;
          }
        }
        if (row) {
          const box = all.find(function (i) {
            return i.role === 'AXCheckBox' &&
                   i.path.length > row.path.length && isPrefix(row.path, i.path);
          });
          if (box) { clickEl(byPath(root, box.path)); return 'checkbox'; }
          clickEl(byPath(root, row.path)); return 'row';
        }
        clickEl(byPath(root, hit.path));
        return 'text';
      }
      case 'find_row_with_text': {
        const { root } = scopeOf(A);
        const groups = rowsWithText(root, new RegExp(A.re, 'i'), A.depth, 600);
        if (!groups.length) throw new Error('NOHIT no table row matching ' + A.re);
        let pos = null;
        try { pos = center(byPath(root, groups[0].row.path)); } catch (e) {}
        return { text: groups[0].hits[0], row: groups[0].row, pos: pos,
                 matches: groups.length };
      }
      case 'picker_count': {
        const rw = resolveWin(A.win);
        let root = rw.w;
        const pops = findIn(rw.w, { roles: ['AXPopover'], depth: 3, cap: 250 });
        if (pops.length) root = byPath(rw.w, pops[0].path);
        return pickerCount(root);
      }
      case 'select_member': {
        // one round trip per member: type into the search field, find the
        // filtered row, real mouse click, confirm via the selection counter.
        // The popover is located fresh every call, selections shift its path.
        ObjC.import('CoreGraphics');
        const rw = resolveWin(A.win);
        let root = rw.w;
        const pops = findIn(rw.w, { roles: ['AXPopover'], depth: 3, cap: 250 });
        if (pops.length) root = byPath(rw.w, pops[0].path);
        const flds = findIn(root, { roles: ['AXTextField'], depth: 2, cap: 80 });
        if (!flds.length) throw new Error('NOHIT no search field in picker');
        const fld = byPath(root, flds[0].path);
        try { fld.attributes.byName('AXFocused').value = true; } catch (e) {}
        fld.attributes.byName('AXValue').value = A.name;
        delay(0.35);
        const groups = rowsWithText(root, new RegExp(A.re, 'i'),
                                    A.depth || 10, 500);
        if (!groups.length) {
          return { ok: false, reason: 'no table row matching ' + A.name };
        }
        // never guess between people: click only the unique row whose name
        // equals the target exactly, otherwise skip for manual invite
        const wanted = A.name.trim().toLowerCase();
        function isExact(g) {
          return g.hits.some(function (h) {
            return h.value.trim().toLowerCase() === wanted ||
                   h.title.trim().toLowerCase() === wanted;
          });
        }
        const exact = groups.filter(isExact);
        let chosen = null;
        if (exact.length === 1) {
          chosen = exact[0];
        } else if (exact.length > 1) {
          return { ok: false, ambiguous: exact.length,
                   reason: exact.length + ' friends share this exact name, ' +
                           'skipped for safety' };
        } else {
          return { ok: false, ambiguous: groups.length,
                   reason: 'no exact name match (' + groups.length +
                           ' partial), skipped for safety' };
        }
        try {
          byPath(root, chosen.row.path).actions
            .byName('AXScrollToVisible').perform();
          delay(0.3);
        } catch (e) {}
        const pos = center(byPath(root, chosen.row.path));
        if (!pos) return { ok: false, reason: 'row has no position' };
        // a click outside the visible list would hit something else
        let area = null;
        for (let q = 1; q < chosen.row.path.length; q++) {
          const pe = byPath(root, chosen.row.path.slice(0, q));
          if (S(attr(pe, 'AXRole')) === 'AXScrollArea') area = pe;
        }
        if (area) {
          let ap = attr(area, 'AXPosition'), az = attr(area, 'AXSize');
          if (ap && ap.x !== undefined) ap = [ap.x, ap.y];
          if (az && az.width !== undefined) az = [az.width, az.height];
          if (ap && az && ap.length === 2 && az.length === 2 &&
              (pos[0] < ap[0] || pos[0] > ap[0] + az[0] ||
               pos[1] < ap[1] || pos[1] > ap[1] + az[1])) {
            return { ok: false,
                     reason: 'row is outside the visible picker list, ' +
                             'skipped for safety' };
          }
        }
        proc().frontmost = true;
        function post(type) {
          const ev = $.CGEventCreateMouseEvent($(), type,
                                               $.CGPointMake(pos[0], pos[1]), 0);
          $.CGEventPost(0, ev);
        }
        post(5); delay(0.05); post(1); delay(0.04); post(2);
        let got = null;
        for (let t = 0; t < 6; t++) {
          delay(0.25);
          got = pickerCount(root);
          if (got === null || got >= A.want) break;
        }
        if (got !== null && got < A.want) {
          return { ok: false, reason: 'row click did not register', count: got };
        }
        return { ok: true, count: got };
      }
      case 'click_at': {
        const { root } = scopeOf(A);
        let el;
        if (A.path) {
          el = byPath(root, A.path);
        } else {
          const hits = findIn(root, A.sel || {});
          if (!hits.length) throw new Error('NOHIT nothing matched selector');
          el = byPath(root, hits[A.nth || 0].path);
        }
        const c = center(el);
        if (!c) throw new Error('CLICKFAIL no position on element');
        try { proc().click({ at: c }); return ['procclick', c]; } catch (e) {}
        try { se.click(null, { at: c }); return ['seclick', c]; } catch (e) {}
        se.click({ at: c });
        return ['seclick2', c];
      }
      case 'pos': {
        const { root } = scopeOf(A);
        const el = byPath(root, A.path);
        const c = center(el);
        if (!c) throw new Error('CLICKFAIL no position on element');
        return c;
      }
      case 'mouse_click': {
        // a real mouse event through CoreGraphics, for views that ignore
        // accessibility presses
        ObjC.import('CoreGraphics');
        function post(type) {
          const ev = $.CGEventCreateMouseEvent($(), type,
                                               $.CGPointMake(A.x, A.y), 0);
          $.CGEventPost(0, ev);
        }
        post(5);
        delay(0.05);
        const n = A.clicks || 1;
        for (let i = 0; i < n; i++) {
          post(1);
          delay(0.04);
          post(2);
          if (i + 1 < n) delay(0.12);
        }
        return true;
      }
      case 'right_click': {
        ObjC.import('CoreGraphics');
        proc().frontmost = true;
        function rpost(type, btn) {
          const ev = $.CGEventCreateMouseEvent($(), type,
                                               $.CGPointMake(A.x, A.y), btn);
          $.CGEventPost(0, ev);
        }
        rpost(5, 0); delay(0.05); rpost(3, 1); delay(0.05); rpost(4, 1);
        return true;
      }
      case 'popup_menu': {
        // the context menu of a friend row hangs under the row itself
        const { root } = scopeOf(A);
        const el = byPath(root, A.path);
        function findMenu(e, d) {
          const ks = kids(e);
          for (let i = 0; i < ks.length; i++) {
            if (S(attr(ks[i], 'AXRole')) === 'AXMenu') return ks[i];
            if (d < 3) { const m = findMenu(ks[i], d + 1); if (m) return m; }
          }
          return null;
        }
        const menu = findMenu(el, 0);
        if (!menu) throw new Error('NOMENU no context menu appeared');
        const items = menu.menuItems();
        const titles = [];
        for (let i = 0; i < items.length; i++) {
          let t = ''; try { t = S(items[i].title()); } catch (e) {}
          titles.push(t);
        }
        if (A.list) return titles;
        const at = titles.indexOf(A.item);
        if (at < 0) throw new Error('NOHIT menu has no item ' + A.item);
        items[at].actions.byName('AXPress').perform();
        return titles[at];
      }
      case 'cg_windows': {
        // the Edit Info and delete dialogs are invisible to accessibility
        // but exist as screen windows, so find them by their bounds
        ObjC.import('CoreGraphics'); ObjC.import('Foundation');
        const arr = ObjC.deepUnwrap(ObjC.castRefToObject(
          $.CGWindowListCopyWindowInfo(1, 0)));
        return arr.filter(function (w) {
          return w.kCGWindowOwnerName === appName;
        }).map(function (w) {
          const b = w.kCGWindowBounds;
          return { name: S(w.kCGWindowName), layer: w.kCGWindowLayer,
                   x: b.X, y: b.Y, w: b.Width, h: b.Height };
        });
      }
      case 'front_app': {
        const f = se.applicationProcesses.whose({ frontmost: true })();
        return f.length ? S(f[0].name()) : '';
      }
      case 'setattr': {
        const { root } = scopeOf(A);
        let el;
        if (A.path) {
          el = byPath(root, A.path);
        } else {
          const hits = findIn(root, A.sel || {});
          if (!hits.length) throw new Error('NOHIT nothing matched selector');
          el = byPath(root, hits[A.nth || 0].path);
        }
        el.attributes.byName(A.name).value = A.value;
        return true;
      }
      default:
        throw new Error('BADCMD ' + cmd);
    }
  })();
  return JSON.stringify(out);
}
'''


def ui(cmd, **args):
    args.setdefault("app", APP_NAME)
    payload = json.dumps(args, ensure_ascii=False)
    try:
        p = subprocess.run(
            ["osascript", "-l", "JavaScript", "-", cmd, payload],
            input=JXA_SRC, capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise UIError(f"{cmd}: osascript timed out")
    if p.returncode != 0:
        err = (p.stderr or "").strip()
        low = err.lower()
        if ("assistive access" in low or "not authorized" in low
                or "-25211" in err or "-1743" in err or "(1002)" in err):
            raise UIPermissionError(
                "macOS is blocking UI automation.\n"
                f"  raw error: {err}\n"
                "Fix: System Settings > Privacy & Security > Accessibility, enable the app\n"
                "running this script (Terminal, iTerm, ...). Also approve the Automation\n"
                "prompts for System Events and KakaoTalk, or check\n"
                "Privacy & Security > Automation. Then rerun."
            )
        raise UIError(f"{cmd}: {err}")
    out = p.stdout.strip()
    return json.loads(out) if out else None


# ------------------------------------------------------------ small helpers

def contains_any(text, keys):
    t = text.lower()
    return any(k.lower() in t for k in keys)


def equals_any(text, keys):
    t = text.strip().lower()
    return any(t == k.lower() for k in keys)


def kw_re(*groups):
    keys = []
    for g in groups:
        keys += KW[g]
    return "|".join(re.escape(k) for k in keys)


def entry_text(e):
    return " | ".join([e["title"], e["value"], e["desc"], e["help"], e["ph"]])


def dump_text(entries):
    return "\n".join(entry_text(e) for e in entries)


def diff_new(before, after):
    key = lambda e: (e["role"], e["title"], e["value"], e["desc"], e["ph"])
    seen = Counter(key(e) for e in before)
    out = []
    for e in after:
        k = key(e)
        if seen[k] > 0:
            seen[k] -= 1
        else:
            out.append(e)
    return out


def dbg_write(tag, obj):
    DEBUG_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%H%M%S")
    path = DEBUG_DIR / f"{tag}_{ts}.json"
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


# ------------------------------------------------------------ sheet reading

def sheet_export_url(url):
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]+)", url)
    if not m:
        sys.exit("error: that does not look like a Google Sheets URL")
    out = f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=csv"
    mg = re.search(r"[#?&]gid=(\d+)", url)
    if mg:
        out += f"&gid={mg.group(1)}"
    return out


def fetch_sheet(url):
    export = sheet_export_url(url)
    req = urllib.request.Request(export, headers={"User-Agent": "Mozilla/5.0"})
    data = None
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
    except Exception as e:
        # python.org installs often lack SSL certs, curl uses the system store
        p = subprocess.run(["curl", "-sL", "--max-time", "30", export],
                           capture_output=True)
        if p.returncode == 0 and p.stdout:
            data = p.stdout
        else:
            sys.exit(f"error: could not fetch the sheet ({e})")
    if data.lstrip()[:1] == b"<":
        sys.exit("error: Google returned a login page, not CSV.\n"
                 "Share the sheet as 'Anyone with the link: Viewer',\n"
                 "or download it as CSV and pass --csv <file>.")
    return data.decode("utf-8-sig", errors="replace")


class Row:
    def __init__(self, row, name, id_raw):
        self.row = row
        self.name = name
        self.id_raw = id_raw
        self.id = ""
        self.status = ""
        self.detail = ""
        self.nickname = ""
        self.tagged = ""


def classify_id(raw):
    s = unicodedata.normalize("NFKC", raw).strip().strip("'\"")
    if s.startswith("@"):
        s = s[1:]
    s = s.lower()
    if not s:
        return s, "no_id", "empty cell"
    if "open.kakao.com" in s or s.startswith("http"):
        return s, "openchat_link", "this is an open chat link, not a KakaoTalk ID"
    if re.fullmatch(r"[+\d][\d\s\-]{8,}", s):
        return s, "phone_number", "looks like a phone number, not a KakaoTalk ID"
    if not ID_RE.fullmatch(s):
        return s, "invalid_format", "IDs are 4-20 chars of a-z 0-9 . _ -"
    return s, "ok", ""


def is_generic_id_header(c):
    if any(k in c for k in ID_EXCLUDE_KEYS):
        return False
    return bool(ID_WORD_RE.search(c)) or "아이디" in c


def detect_columns(header, args):
    if args.name_col and args.id_col:
        return args.name_col - 1, args.id_col - 1
    low = [c.strip().lower() for c in header]
    name_col = next((i for i, c in enumerate(low)
                     if any(k in c for k in NAME_KEYS)), None)
    id_col = next((i for i, c in enumerate(low)
                   if any(k in c for k in ID_KAKAO_KEYS)), None)
    if id_col is None:
        id_col = next((i for i, c in enumerate(low)
                       if i != name_col and is_generic_id_header(c)), None)
    if args.name_col:
        name_col = args.name_col - 1
    if args.id_col:
        id_col = args.id_col - 1
    if id_col is None:
        sys.exit("error: could not find the KakaoTalk ID column.\n"
                 f"  headers: {header}\n"
                 "Pass --id-col N (and --name-col N), 1-based.")
    return name_col, id_col


def load_rows(args):
    if getattr(args, "id", None):
        r = Row(1, "(cli)", args.id)
        r.id, r.status, r.detail = classify_id(args.id)
        return [r], ("cli", None)
    if args.csv:
        text = Path(args.csv).read_text(encoding="utf-8-sig")
    elif args.sheet:
        text = fetch_sheet(args.sheet)
    else:
        sys.exit("error: pass --sheet <url> or --csv <file> (or --id for one ID)")
    table = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not table:
        sys.exit("error: the sheet is empty")
    name_col, id_col = detect_columns(table[0], args)
    rows = []
    seen = {}
    for i, rec in enumerate(table[1:], start=2):
        get = lambda c: rec[c].strip() if c is not None and c < len(rec) else ""
        r = Row(i, get(name_col) or f"(row {i})", get(id_col))
        r.id, r.status, r.detail = classify_id(r.id_raw)
        if r.status == "ok":
            if r.id in seen:
                r.status = "duplicate"
                r.detail = f"same ID as row {seen[r.id]}"
            else:
                seen[r.id] = r.row
        rows.append(r)
    header_note = (table[0][name_col] if name_col is not None else "(none)",
                   table[0][id_col])
    return rows, header_note


# --------------------------------------------------------------- reporting

FLAG_STATUSES = {"no_id", "invalid_format", "openchat_link", "phone_number",
                 "not_found", "no_add_button", "add_failed", "ui_lost",
                 "select_failed", "ambiguous_name", "tag_failed", "no_nickname",
                 "missing", "delete_failed"}


def write_report(rows, tag):
    REPORTS.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = REPORTS / f"{tag}_{ts}.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["row", "name", "id_raw", "id", "status", "nickname",
                    "tagged_name", "detail"])
        for r in rows:
            w.writerow([r.row, r.name, r.id_raw, r.id, r.status, r.nickname,
                        r.tagged, r.detail])
    return path


def print_summary(rows, report_path, summary_only=False):
    if not summary_only:
        print(f"\n{'row':>4}  {'name':<16} {'id':<22} {'status':<15} detail")
        for r in rows:
            print(f"{r.row:>4}  {r.name[:16]:<16} {r.id[:22]:<22} "
                  f"{r.status:<15} {r.detail[:60]}")
    counts = Counter(r.status for r in rows)
    print("\ncounts:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    flagged = [r for r in rows if r.status in FLAG_STATUSES]
    if flagged:
        print(f"\nFLAGGED ({len(flagged)}):")
        for r in flagged:
            print(f"  row {r.row:<3} {r.name[:16]:<16} '{r.id_raw}'  "
                  f"{r.status}: {r.detail[:80]}")
    else:
        print("\nno flagged IDs")
    if report_path:
        print(f"\nreport: {report_path}")
    return 2 if flagged else 0


def confirm(plan, yes):
    print(plan)
    if yes:
        return
    if input("Type yes to continue: ").strip().lower() not in ("y", "yes"):
        sys.exit("aborted")


# --------------------------------------------------------- KakaoTalk flows

def main_win():
    return {"re": f"^{re.escape(APP_NAME)}$", "titleOnly": True}


def recover_main_window():
    """KakaoTalk hides its main window on Esc or close. Reopen and raise it."""
    def has_main():
        try:
            return any(w["title"] == APP_NAME for w in ui("windows"))
        except UIError:
            return False
    if not has_main():
        subprocess.run(["open", "-a", APP_NAME], check=False)
        for _ in range(12):
            time.sleep(0.8)
            if has_main():
                break
        else:
            raise UIError(f"could not reopen the {APP_NAME} main window")
    ui("raise")
    time.sleep(0.3)


def ensure_ready():
    procs = ui("procs")
    if APP_NAME not in procs:
        subprocess.run(["open", "-a", APP_NAME], check=False)
        for _ in range(30):
            time.sleep(1)
            if APP_NAME in ui("procs"):
                break
        else:
            raise UIError(f"{APP_NAME} did not start")
        time.sleep(2)
    recover_main_window()
    front = ui("dump", win="front", depth=4, maxNodes=150)
    blob = dump_text(front)
    if any(e["role"] == "AXSecureTextField" for e in front) or \
            contains_any(blob, KW["locked"]):
        raise UIError("KakaoTalk looks locked or logged out. "
                      "Unlock it, open the main window, and rerun.")


def find_popover(win):
    """The add-friend and new-chat popovers attach under the main window,
    usually inside a scroll area, so a shallow scoped search finds them."""
    hits = ui("find", win=win, maxNodes=250,
              sel={"roles": ["AXPopover"], "depth": 3})["hits"]
    return hits[0]["path"] if hits else None


def close_leftover_popovers(mw):
    """Esc until no popover remains. One Esc can just clear a search field, so
    it can take more than one."""
    for _ in range(4):
        if find_popover(mw) is None:
            return
        ui("raise_win", win=mw)
        ui("key", code=KEY_ESC)
        time.sleep(0.4)


def close_dialog():
    """Close a popover or dialog if one is actually open. Esc is never sent to
    the bare main window, KakaoTalk hides the whole window on Esc."""
    try:
        ws = ui("windows")
        if not ws:
            return
        if any(w["title"] == APP_NAME for w in ws):
            mw = main_win()
            if find_popover(mw) is not None:
                close_leftover_popovers(mw)
                return
        if ws[0]["title"] not in (APP_NAME, ""):
            areas = ui("find", win=0, maxNodes=300,
                       sel={"roles": ["AXTextArea"], "depth": 8})["hits"]
            if not areas:
                ui("raise")
                ui("key", code=KEY_ESC)
                time.sleep(0.3)
    except UIError:
        pass


def open_add_dialog():
    """Friends tab, Add to Friends List popover, ID mode. Returns (win, root)."""
    mw = main_win()
    try:
        ui("raise_win", win=mw)
    except UIError:
        recover_main_window()
        ui("raise_win", win=mw)
    time.sleep(0.3)
    # leftover popover from the previous ID must go, so its result can never
    # be mistaken for the next one
    close_leftover_popovers(mw)
    ui("key", code=KEY_CMD1, mods=["command down"])
    time.sleep(0.6)
    btns = ui("find", win=mw, maxNodes=200,
              sel={"roles": ["AXButton"], "re": kw_re("add_friend"),
                   "depth": 2})["hits"]
    if not btns:
        raise UIError("Add to Friends List button not found on the "
                      "Friends tab, run 'inspect dump' to calibrate")
    ui("click", win=mw, path=btns[0]["path"])
    root = None
    for _ in range(8):
        time.sleep(0.5)
        root = find_popover(mw)
        if root:
            break
    if root is None:
        raise UIError("the add-friend popover did not open")
    tabs = ui("find", win=mw, root=root,
              sel={"roles": ["AXButton"], "depth": 2})["hits"]
    id_tab = next((b for b in tabs
                   if equals_any(b["desc"], KW["by_id_tab_exact"])
                   or equals_any(b["title"], KW["by_id_tab_exact"])), None)
    if id_tab:
        ui("click", win=mw, root=root, path=id_tab["path"])
        time.sleep(0.5)
    return mw, root


def find_id_field(win, root):
    hits = ui("find", win=win, root=root,
              sel={"roles": ["AXTextField"], "depth": 3})["hits"]
    if not hits:
        raise UIError("no text field in the add-friend popover")
    for h in hits:
        if contains_any(h["ph"] + " " + h["desc"], KW["id_field"]):
            return h
    return hits[-1]


def pick_nickname(new_entries, kid):
    skip_groups = ["add_btn", "already", "not_found", "one_to_one"]
    for e in new_entries:
        if e["role"] != "AXStaticText":
            continue
        for v in (e["value"].strip(), e["title"].strip()):
            if not v or len(v) > 60:
                continue
            if v.lower() == kid.lower():
                continue
            # "id" is a mode button label, but only as the whole text, a
            # name like "David" must not be skipped
            if equals_any(v, KW["by_id_tab_exact"]):
                continue
            if any(contains_any(v, KW[g]) for g in skip_groups):
                continue
            return v
    return ""


def lookup_one(kid, do_add, debug=False):
    """One pass of the add-by-ID popover. Returns (status, nickname, detail)."""
    win, root = open_add_dialog()
    fld = find_id_field(win, root)
    ui("setvalue", win=win, root=root, path=fld["path"], text=kid)
    before = ui("dump", win=win, root=root, depth=4)
    ui("raise_win", win=win)
    time.sleep(0.2)
    ui("key", code=KEY_RETURN)

    status, nickname, detail = "ui_lost", "", ""
    add_btn_path = None
    deadline = time.time() + 10
    after = []
    while time.time() < deadline:
        time.sleep(0.8)
        after = ui("dump", win=win, root=root, depth=4)
        if contains_any(dump_text(after), KW["restricted"]):
            raise RestrictedError(
                "KakaoTalk showed a restriction warning. Stopping so your "
                "account is not flagged. Wait a while, then continue with "
                "--offset. Text seen: " + dump_text(after)[:200])
        new = diff_new(before, after)
        if not new:
            continue
        blob = dump_text(new)
        if contains_any(blob, KW["not_found"]):
            status = "not_found"
            detail = "wrong ID, or the person disabled search by ID"
            break
        btns = [e for e in new if e["role"] == "AXButton"
                and contains_any(e["title"] + " " + e["desc"], KW["add_btn"])]
        if btns:
            status = "found"
            add_btn_path = btns[0]["path"]
            nickname = pick_nickname(new, kid)
            break
        if contains_any(blob, KW["already"]) or contains_any(blob, KW["one_to_one"]):
            status = "already_friend"
            nickname = pick_nickname(new, kid)
            break
        profile = [e for e in new if e["role"] == "AXButton"
                   and e["desc"].strip().lower() == "profile"]
        if profile:
            status = "no_add_button"
            nickname = pick_nickname(new, kid)
            detail = "profile shown but no add button, maybe already a friend: " \
                     + dump_text(new).strip()[:120]
            break

    if status == "ui_lost":
        detail = "no recognizable search result"
        if debug:
            detail += f", dump: {dbg_write('lookup_' + kid, after)}"

    if do_add and status == "found":
        try:
            ui("click", win=win, root=root, path=add_btn_path)
        except UIError as e:
            status, detail = "add_failed", str(e)[:160]
        else:
            # the click is the add. The check below is only confirmation and
            # the popover often redraws under it, so its failure must never
            # downgrade the status to add_failed.
            status = "added"
            time.sleep(1.2)
            try:
                nroot = find_popover(win)
                post = ui("dump", win=win, root=nroot, depth=4) if nroot else []
                still = [e for e in diff_new(before, post)
                         if e["role"] == "AXButton"
                         and contains_any(e["title"] + " " + e["desc"],
                                          KW["add_btn"])]
                if still:
                    status, detail = "add_failed", "add button did not respond"
                    if debug:
                        detail += f", dump: {dbg_write('add_' + kid, post)}"
            except UIError:
                detail = "added, result screen not verified"

    if status in ("found", "added", "already_friend") and not nickname:
        note = "profile name not captured"
        if debug:
            note += f", dump: {dbg_write('nick_' + kid, after)}"
        detail = (detail + "; " if detail else "") + note

    close_dialog()
    return status, nickname, detail


def run_id_pass(rows, do_add, delay, limit, offset, debug, tag=None):
    todo = [r for r in rows if r.status == "ok"][offset:]
    if limit:
        todo = todo[:limit]
    verb = "add" if do_add else "look up"
    print(f"will {verb} {len(todo)} IDs, about {delay:.0f}s apart\n")
    done = 0
    consec_lost = 0
    try:
        ensure_ready()
        for r in todo:
            last_err = None
            for attempt in (1, 2):
                try:
                    r.status, r.nickname, r.detail = \
                        lookup_one(r.id, do_add, debug)
                    last_err = None
                    break
                except (RestrictedError, UIPermissionError):
                    raise
                except UIError as e:
                    last_err = e
                    close_dialog()
                    recover_main_window()
                    time.sleep(1.0)
            if last_err is not None:
                r.status, r.detail = "ui_lost", str(last_err)[:160]
                consec_lost += 1
            else:
                consec_lost = 0
                if tag and r.status == "added":
                    ledger_add(tag, r)
            print(f"  {r.id:<22} -> {r.status}"
                  + (f" ({r.nickname})" if r.nickname else ""))
            done += 1
            if consec_lost >= 3:
                print("\nstopping early: 3 IDs in a row failed even after "
                      "retries. Fix whatever is covering or closing KakaoTalk, "
                      "then rerun with --retry-from on this report.",
                      file=sys.stderr)
                break
            time.sleep(delay)
    except RestrictedError as e:
        print(f"\nSTOPPED: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\ninterrupted, writing partial report", file=sys.stderr)
    print(f"\nprocessed {done}/{len(todo)}")
    return rows


def window_titles():
    return [w["title"] for w in ui("windows")]


def open_new_chat_picker(debug=False):
    """Chats tab, Add chatroom popover, Regular Chat, then the member picker.
    Returns (win, root) for the member picker."""
    mw = main_win()
    try:
        ui("raise_win", win=mw)
    except UIError:
        recover_main_window()
        ui("raise_win", win=mw)
    time.sleep(0.3)
    close_leftover_popovers(mw)
    ui("key", code=KEY_CMD2, mods=["command down"])
    time.sleep(0.6)
    btns = ui("find", win=mw, maxNodes=200,
              sel={"roles": ["AXButton"], "re": kw_re("new_chat"),
                   "depth": 2})["hits"]
    if not btns:
        raise UIError("Add chatroom button not found on the Chats tab")
    ui("click", win=mw, path=btns[0]["path"])
    root = None
    for _ in range(8):
        time.sleep(0.5)
        root = find_popover(mw)
        if root:
            break
    if root is None:
        raise UIError("the new chat popover did not open")

    # the chat type buttons are labeled (Regular Chat, Team Chat, Open Chat),
    # the label can sit on the button or in a static text inside it
    ents = ui("dump", win=mw, root=root, depth=4)
    btn_ents = [e for e in ents if e["role"] == "AXButton"]
    target = next((b for b in btn_ents
                   if contains_any(entry_text(b), KW["chat_type_normal"])), None)
    if target is None:
        stat = next((e for e in ents
                     if contains_any(entry_text(e), KW["chat_type_normal"])), None)
        if stat:
            for b in btn_ents:
                if len(b["path"]) < len(stat["path"]) \
                        and stat["path"][:len(b["path"])] == b["path"]:
                    if target is None or len(b["path"]) > len(target["path"]):
                        target = b
    if target is None:
        # calibrated: the three type buttons carry no accessible label at all
        # (title '', desc 'button'), in layout order Regular, Team, Open, while
        # the nearby-chat buttons below them are titled. First unlabeled wins.
        generic = [b for b in btn_ents
                   if not b["title"].strip() and not b["help"].strip()
                   and b["desc"].strip().lower() in ("", "button")]
        if generic:
            target = generic[0]
    if target is None:
        if debug:
            dbg_write("newchat_popover", ents)
        raise UIError("Regular Chat button not found in the new chat popover")
    ui("click", win=mw, root=root, path=target["path"])

    # the member picker is normally the same popover with new content, so
    # check that first and scan other windows only as a fallback
    deadline = time.time() + 6
    while time.time() < deadline:
        time.sleep(0.5)
        pop = find_popover(mw)
        if pop is not None:
            flds = ui("find", win=mw, root=pop, maxNodes=80,
                      sel={"roles": ["AXTextField"], "depth": 2})["hits"]
            if flds:
                return mw, pop
            continue
        for w in ui("windows"):
            if w["title"] == APP_NAME or not w["title"]:
                continue
            spec = {"re": f"^{re.escape(w['title'])}$", "titleOnly": True}
            try:
                flds = ui("find", win=spec, maxNodes=400,
                          sel={"roles": ["AXTextField"], "depth": 8})["hits"]
            except UIError:
                continue
            if flds and not any(
                    ui("find", win=spec, maxNodes=200,
                       sel={"roles": ["AXTextArea"], "depth": 8})["hits"]):
                return spec, None
    raise UIError("the member picker did not appear, run with --debug and "
                  "send debug/ dumps to calibrate")


def picker_selected_count(win, root):
    """The picker header shows the selection count (Choose Friends N).
    Returns the count, or None when no counter is exposed."""
    try:
        return ui("picker_count", win=win, root=root)
    except UIError:
        return None


def pick_confirm_button(win, root):
    hits = ui("find", win=win, root=root, maxNodes=500,
              sel={"roles": ["AXButton"], "re": kw_re("picker_confirm"),
                   "depth": 8})["hits"]
    if not hits:
        raise UIError("no confirm button found in the picker")
    for h in hits:
        if equals_any(h["title"], KW["picker_confirm"]) \
                or equals_any(h["desc"], KW["picker_confirm"]):
            return h
    return hits[0]


def finish_group_setup(room_name, debug=False):
    """After Next the picker may show a group settings step that asks for the
    chatroom name. Fill it if present and press the final confirm."""
    mw = main_win()
    named = False
    deadline = time.time() + 8
    while time.time() < deadline:
        time.sleep(0.6)
        pop = find_popover(mw)
        if pop is None:
            return named
        ents = ui("dump", win=mw, root=pop, depth=5, maxNodes=400)
        flds = [e for e in ents if e["role"] == "AXTextField"]
        if any(contains_any(f["ph"] + " " + f["desc"], ["search", "검색"])
               for f in flds):
            # still on the friend picker, give it a moment
            continue
        btns = [e for e in ents if e["role"] == "AXButton"]
        okb = next((b for b in btns
                    if equals_any(b["title"], KW["picker_confirm"])
                    or equals_any(b["desc"], KW["picker_confirm"])), None)
        if flds:
            fld = next((f for f in flds
                        if contains_any(f["ph"] + " " + f["desc"] + " "
                                        + f["title"], KW["room_name"])),
                       flds[0])
            ui("setvalue", win=mw, root=pop, path=fld["path"], text=room_name)
            named = True
            time.sleep(0.3)
        if okb is not None:
            ui("click", win=mw, root=pop, path=okb["path"])
        else:
            if debug:
                dbg_write("group_setup_no_confirm", ents)
            ui("raise_win", win=mw)
            ui("key", code=KEY_RETURN)
        return named
    if debug:
        try:
            pop = find_popover(mw)
            if pop is not None:
                dbg_write("group_setup_timeout",
                          ui("dump", win=mw, root=pop, depth=5))
        except UIError:
            pass
    return named


def fill_group_dialog(before, room_name):
    """The 'Set Group Chatroom Information' dialog that follows Next cannot be
    read by accessibility, so it is found as a screen window, the name is
    pasted into its field and OK is clicked by position. Returns False when
    no dialog of the expected size shows up."""
    dlg = new_dialog(before, timeout=8)
    if dlg is None or not (300 <= dlg["w"] <= 360 and 450 <= dlg["h"] <= 560):
        return False
    if not front_is_kakao():
        raise UIError("KakaoTalk is not the frontmost app, not typing")
    cx = dlg["x"] + dlg["w"] / 2
    ui("mouse_click", x=cx, y=dlg["y"] + 213)                 # the name field
    time.sleep(0.3)
    if not front_is_kakao():
        raise UIError("KakaoTalk is not the frontmost app, not typing")
    paste_replace(room_name)
    ui("mouse_click",
       x=dlg["x"] + SHADOW_X + (dlg["w"] - 2 * SHADOW_X) * 0.72,
       y=dlg["y"] + dlg["h"] - SHADOW_Y - 34)                 # OK
    time.sleep(1.5)
    return True


def create_room(members, room_name, message, debug=False):
    """members: list of (display_name, id). Returns a result dict."""
    ensure_ready()
    titles_before = window_titles()
    win, root = open_new_chat_picker(debug)

    selection = {}
    n_selected = picker_selected_count(win, root) or 0
    consec_fail = 0
    for name, kid in members:
        err = None
        for attempt in (1, 2):
            try:
                res = ui("select_member", win=win, root=root, name=name,
                         re=re.escape(name), want=n_selected + 1)
                if not res.get("ok"):
                    if res.get("ambiguous"):
                        selection[kid] = f"ambiguous_name: {res.get('reason')}"
                        err = None
                        break
                    raise UIError(res.get("reason", "selection failed"))
                got = res.get("count")
                n_selected = got if got is not None else n_selected + 1
                selection[kid] = "selected"
                err = None
                break
            except UIError as e:
                err = e
                time.sleep(0.5)
        if err is not None:
            selection[kid] = f"select_failed: {str(err)[:80]}"
            if debug:
                try:
                    dbg_write("picker_" + kid,
                              ui("dump", win=win, root=root, depth=8))
                except UIError:
                    pass
        print(f"  {name[:20]:<20} -> {selection[kid]}")
        if selection[kid].startswith("select_failed"):
            consec_fail += 1
            if consec_fail >= 5:
                close_dialog()
                raise UIError("5 selections in a row failed, stopping before "
                              "creating a room. Is the KakaoTalk window still "
                              "open and unlocked?")
        else:
            consec_fail = 0
    picked = sum(1 for v in selection.values() if v.startswith("selected"))
    if not picked:
        close_dialog()
        raise UIError("nobody could be selected in the picker, room not created")

    # with many people selected the popover re-lays itself out and element
    # paths go stale, so find the confirm button fresh on every attempt
    ok_pos = None
    before_win = cg_windows()
    for attempt in (1, 2, 3):
        try:
            if root is not None:
                root = find_popover(win) or root
            ok = pick_confirm_button(win, root)
            ok_pos = None
            try:
                ok_pos = ui("pos", win=win, root=root, path=ok["path"])
            except UIError:
                pass
            ui("click", win=win, root=root, path=ok["path"])
            break
        except UIError:
            if attempt == 3:
                raise
            time.sleep(1.0)
    time.sleep(1.0)
    try:
        f2 = ui("find", win=win, root=root,
                sel={"roles": ["AXTextField"], "depth": 4})["hits"]
        still_picker = any(contains_any(h["ph"] + " " + h["desc"],
                                        ["search", "검색"]) for h in f2)
    except UIError:
        still_picker = False
    if still_picker and ok_pos:
        ui("mouse_click", x=ok_pos[0], y=ok_pos[1])
        time.sleep(1.0)

    named = False
    try:
        named = fill_group_dialog(before_win, room_name)
    except UIError:
        named = False
    if not named:
        try:
            named = finish_group_setup(room_name, debug)
        except UIError:
            named = False

    room_spec = wait_room_window(titles_before, room_name, debug)
    if room_spec is None:
        return {"selection": selection, "named": named, "sent": False,
                "note": "could not identify the new chatroom window, the room "
                        "may exist but the name and message were not applied"}

    if not named:
        named = try_rename(room_spec, room_name, debug)
    sent = send_message(room_spec, message)
    return {"selection": selection, "named": named, "sent": sent, "note": ""}


def wait_room_window(titles_before, room_name, debug=False):
    """Only accept a window that did not exist before, so the message can
    never land in some other open chat, not even an old room with the same
    name. Big rooms take a while to open, so wait up to 30s."""
    deadline = time.time() + 30
    seen = []
    while time.time() < deadline:
        for w in ui("windows"):
            t = w["title"]
            if not t or t == APP_NAME or t in titles_before:
                continue
            seen.append(t)
            spec = {"re": f"^{re.escape(t)}$", "titleOnly": True}
            try:
                areas = ui("find", win=spec, maxNodes=1500,
                           sel={"roles": ["AXTextArea"], "depth": 14,
                                "cap": 1500})["hits"]
            except UIError:
                continue
            if areas:
                return spec
        time.sleep(0.8)
    if debug:
        dbg_write("room_window_missing", {"before": titles_before,
                                          "seen": seen,
                                          "now": window_titles()})
    return None


def try_rename(room_spec, room_name, debug=False):
    try:
        ui("raise_win", win=room_spec)
        time.sleep(0.3)
        ui("menu_click", top=kw_re("menu_chats_top"),
           item=kw_re("room_settings_menu"))
        time.sleep(1.0)
        found = ui("find_all", maxNodes=800,
                   sel={"roles": ["AXTextField"], "depth": 10})
        for grp in found:
            for h in grp["hits"]:
                if contains_any(h["ph"] + " " + h["desc"] + " " + h["title"],
                                KW["room_name"]):
                    ui("setvalue", win=grp["win"], path=h["path"], text=room_name)
                    time.sleep(0.3)
                    okb = pick_confirm_button(grp["win"], None)
                    ui("click", win=grp["win"], path=okb["path"])
                    time.sleep(0.5)
                    close_dialog()
                    return True
        if debug:
            dbg_write("rename", found)
        close_dialog()
    except UIError:
        close_dialog()
    return False


def send_message(room_spec, message):
    areas = ui("find", win=room_spec, maxNodes=800,
               sel={"roles": ["AXTextArea"], "depth": 10})["hits"]
    if not areas:
        return False
    ui("setvalue", win=room_spec, path=areas[-1]["path"], text=message)
    ui("raise_win", win=room_spec)
    time.sleep(0.3)
    ui("key", code=KEY_RETURN)
    time.sleep(0.8)

    def box_empty():
        try:
            after = ui("find", win=room_spec, maxNodes=800,
                       sel={"roles": ["AXTextArea"], "depth": 10})["hits"]
            return bool(after) and after[-1]["value"].strip() == ""
        except UIError:
            return False

    if box_empty():
        return True
    try:
        btns = ui("find", win=room_spec, maxNodes=800,
                  sel={"roles": ["AXButton"], "depth": 8})["hits"]
        send = next((b for b in btns if equals_any(b["title"], KW["send_btn"])
                     or equals_any(b["desc"], KW["send_btn"])), None)
        if send:
            ui("click", win=room_spec, path=send["path"])
            time.sleep(0.8)
            return box_empty()
    except UIError:
        pass
    return False


# ------------------------------------------- program codes, tagging, cleanup

def normalize_tag(raw):
    tag = unicodedata.normalize("NFKC", raw or "").strip().upper()
    if not TAG_RE.fullmatch(tag):
        raise ValueError("the program code must be 3-4 letters A-Z, "
                         "like MATH or GARD")
    return tag


def ask_tag(value):
    if value:
        try:
            return normalize_tag(value)
        except ValueError as e:
            sys.exit(f"error: {e}")
    if not sys.stdin.isatty():
        sys.exit("error: pass --tag CODE (3-4 letters, like MATH)")
    while True:
        raw = input("Program code (3-4 letters, e.g. MATH or GARD): ")
        try:
            return normalize_tag(raw)
        except ValueError as e:
            print(f"  {e}")


def tagged_name(tag, nickname):
    name = unicodedata.normalize("NFC", nickname).strip()
    return f"{tag} {name}"[:NAME_MAX].rstrip()


def same_name(a, b):
    return unicodedata.normalize("NFC", a).strip() == \
        unicodedata.normalize("NFC", b).strip()


def load_ledger():
    if not LEDGER.exists():
        return []
    try:
        data = json.loads(LEDGER.read_text(encoding="utf-8"))
    except ValueError:
        data = None
    if not isinstance(data, list):
        sys.exit(f"error: {LEDGER} is not a valid ledger, fix or move it "
                 "before continuing")
    return data


def save_ledger(entries):
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(LEDGER)


def ledger_add(tag, r):
    """Remember a person this program added, the moment they are added."""
    entries = load_ledger()
    for e in entries:
        if e["tag"] == tag and e["id"] == r.id and not e.get("deleted_at"):
            e["nickname"] = r.nickname
            break
    else:
        entries.append({"tag": tag, "id": r.id, "name": r.name,
                        "nickname": r.nickname, "tagged_name": "",
                        "renamed": False,
                        "added_at": datetime.now().isoformat(timespec="seconds"),
                        "deleted_at": ""})
    save_ledger(entries)


def ledger_update(tag, kid, **fields):
    entries = load_ledger()
    for e in entries:
        if e["tag"] == tag and e["id"] == kid and not e.get("deleted_at"):
            e.update(fields)
    save_ledger(entries)


def front_is_kakao():
    return ui("front_app") == APP_NAME


def friends_search_field(mw):
    close_leftover_popovers(mw)
    ui("raise_win", win=mw)
    time.sleep(0.3)
    ui("key", code=KEY_CMD1, mods=["command down"])
    time.sleep(0.5)
    for _ in range(2):
        hits = ui("find", win=mw, maxNodes=150,
                  sel={"roles": ["AXTextField"], "depth": 1})["hits"]
        if hits and contains_any(hits[0]["ph"] + " " + hits[0]["desc"],
                                 ["search", "검색"]):
            return hits[0]["path"]
        btns = ui("find", win=mw, maxNodes=150,
                  sel={"roles": ["AXButton"], "re": "^search$",
                       "fields": ["desc"], "depth": 1})["hits"]
        if not btns:
            break
        ui("click", win=mw, path=btns[0]["path"])
        time.sleep(0.6)
    raise UIError("Friends search field not found, run 'inspect dump' to "
                  "calibrate")


def friend_rows(query):
    """Filter the Friends tab by query. Returns (win, list path, rows), rows
    being real friend entries only (headers are dropped). Element indices
    shift between sessions, so everything is found by role, never by index."""
    mw = main_win()
    fld = friends_search_field(mw)
    ui("setvalue", win=mw, path=fld, text=query)
    time.sleep(1.3)
    areas = ui("find", win=mw, maxNodes=150,
               sel={"roles": ["AXScrollArea"], "depth": 1})["hits"]
    if not areas:
        raise UIError("friend list not found")
    sa = areas[0]["path"]
    ents = ui("dump", win=mw, root=sa, depth=5, maxNodes=1500, childCap=300)
    cells = {}
    for e in ents:
        p = e["path"]
        if len(p) == 4 and p[0] == 0:
            cells.setdefault(p[1], []).append(e)
    rows = []
    for r in sorted(cells):
        items = sorted(cells[r], key=lambda e: e["path"][3])
        if not any(e["role"] == "AXButton" and e["desc"] == "Profile"
                   for e in items):
            continue
        name = next((e["value"].strip() for e in items
                     if e["role"] == "AXStaticText" and e["value"].strip()), "")
        rows.append({"row": [0, r], "cell": [0, r, 0], "name": name})
    return mw, sa, rows


def exact_rows(rows, name):
    return [r for r in rows if same_name(r["name"], name)]


def cg_windows():
    return ui("cg_windows")


# dialog windows carry a soft shadow around the visible card
SHADOW_X = 14
SHADOW_Y = 15


def new_dialog(before, timeout=6):
    """The new window that appeared, once its bounds stop changing (it
    animates open)."""
    key = lambda w: (w["x"], w["y"], w["w"], w["h"])
    seen = {key(w) for w in before}
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        time.sleep(0.5)
        fresh = [w for w in cg_windows() if key(w) not in seen]
        cur = max(fresh, key=lambda w: w["w"] * w["h"]) if fresh else None
        if cur is not None and last is not None and key(cur) == key(last):
            return cur
        last = cur
    return None


def dismiss_dialog(before):
    """Esc a dialog left open by a failed step. Esc only goes out when a new
    window really exists, never to the bare main window."""
    try:
        key = lambda w: (w["x"], w["y"], w["w"], w["h"])
        seen = {key(w) for w in before}
        if any(key(w) not in seen for w in cg_windows()):
            ui("key", code=KEY_ESC)
            time.sleep(0.4)
        recover_main_window()
    except UIError:
        pass


def open_row_menu(mw, sa, row, item):
    pos = ui("pos", win=mw, root=sa, path=row["cell"])
    ui("raise_win", win=mw)
    time.sleep(0.3)
    ui("right_click", x=pos[0], y=pos[1])
    time.sleep(0.9)
    return ui("popup_menu", win=mw, root=sa, path=row["row"], item=item)


def paste_replace(text):
    """Replace the focused field's text. Korean cannot be typed key by key
    (it comes out as gibberish), so it goes through the clipboard, which is
    put back afterwards."""
    env = dict(os.environ, LC_ALL="en_US.UTF-8")
    old = subprocess.run(["pbpaste"], capture_output=True, env=env).stdout
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True,
                       env=env)
        ui("key", code=KEY_A, mods=["command down"])
        time.sleep(0.2)
        ui("key", code=KEY_V, mods=["command down"])
        time.sleep(0.5)
    finally:
        subprocess.run(["pbcopy"], input=old, env=env)


def rename_friend(mw, sa, row, new_name):
    """Right-click > Edit info, set the name, click OK. The dialog cannot be
    read, so it is only used when it is found with the expected size, and
    nothing is typed unless KakaoTalk is the frontmost app."""
    before = cg_windows()
    try:
        open_row_menu(mw, sa, row, "Edit info")
        dlg = new_dialog(before)
        if dlg is None or not (280 <= dlg["w"] <= 380 and 340 <= dlg["h"] <= 440):
            raise UIError("the Edit Info dialog was not found where expected")
        if not front_is_kakao():
            raise UIError("KakaoTalk is not the frontmost app, not typing")
        cx = dlg["x"] + dlg["w"] / 2
        ui("mouse_click", x=cx, y=dlg["y"] + SHADOW_Y + 73)  # the name field
        time.sleep(0.3)
        if not front_is_kakao():
            raise UIError("KakaoTalk is not the frontmost app, not typing")
        paste_replace(new_name)
        ui("mouse_click", x=cx,
           y=dlg["y"] + dlg["h"] - SHADOW_Y - 33)             # OK
        time.sleep(1.2)
    except UIError:
        dismiss_dialog(before)
        raise


def delete_friend(mw, sa, row):
    """Right-click > Delete, confirm with OK."""
    before = cg_windows()
    try:
        open_row_menu(mw, sa, row, "Delete")
        dlg = new_dialog(before)
        if dlg is None or not (240 <= dlg["w"] <= 340 and 190 <= dlg["h"] <= 270):
            raise UIError("the delete confirmation was not found where expected")
        if not front_is_kakao():
            raise UIError("KakaoTalk is not the frontmost app, not clicking")
        ui("mouse_click",
           x=dlg["x"] + SHADOW_X + (dlg["w"] - 2 * SHADOW_X) * 0.714,
           y=dlg["y"] + dlg["h"] - SHADOW_Y - 38)
        time.sleep(1.2)
    except UIError:
        dismiss_dialog(before)
        raise


def tag_one(nickname, target):
    """Rename one new friend. Only renames when exactly one friend has this
    exact name, so an existing friend with the same name can never be hit.
    Returns (ok, reason)."""
    mw, sa, rows = friend_rows(nickname)
    exact = exact_rows(rows, nickname)
    if not exact:
        return False, "not found in the friends list by exact name"
    if len(exact) > 1:
        return False, (f"{len(exact)} friends share the exact name "
                       f"'{nickname}', not renamed")
    rename_friend(mw, sa, exact[0], target)
    _, _, after = friend_rows(target)
    if len(exact_rows(after, target)) != 1:
        return False, "rename could not be verified in the friends list"
    return True, ""


def tag_new_friends(rows, tag, delay, debug=False):
    todo = [r for r in rows if r.status == "added" and not r.tagged]
    if not todo:
        return rows
    print(f"\nrenaming {len(todo)} new friends to '{tag} <name>' "
          "(people who were already friends are left alone)\n")
    consec = 0
    stopped = False
    ensure_ready()
    for r in todo:
        if stopped:
            r.status = "tag_failed"
            r.detail = "not renamed, tagging stopped early; rename by hand"
            continue
        if not r.nickname:
            r.status = "tag_failed"
            r.detail = ("added, but no profile name was captured so it was "
                        f"not renamed; rename it to start with {tag} by hand")
            print(f"  {r.id:<22} -> tag_failed (no name)")
            continue
        target = tagged_name(tag, r.nickname)
        try:
            ok, why = tag_one(r.nickname, target)
        except RestrictedError:
            raise
        except UIError as e:
            ok, why = False, str(e)[:120]
            recover_main_window()
        if ok:
            r.tagged = target
            ledger_update(tag, r.id, tagged_name=target, renamed=True,
                          nickname=r.nickname)
            consec = 0
            print(f"  {r.id:<22} -> {target}")
        else:
            r.status = "tag_failed"
            r.detail = why + "; rename it by hand if you want it tracked"
            consec += 1
            print(f"  {r.id:<22} -> tag_failed ({why})")
            if consec >= 3:
                print("\nstopping the renaming: 3 in a row failed. Rename the "
                      "rest by hand.", file=sys.stderr)
                stopped = True
        time.sleep(delay)
    return rows


def cmd_cleanup(args):
    tag = ask_tag(args.tag)
    entries = [e for e in load_ledger()
               if e["tag"] == tag and not e.get("deleted_at")]
    if not entries:
        sys.exit(f"nothing recorded for {tag}, nothing to delete")
    ready = [e for e in entries if e.get("renamed") and e.get("tagged_name")]
    manual = [e for e in entries if e not in ready]
    print(f"program {tag}: {len(ready)} friends can be deleted")
    for e in ready:
        print(f"  {e['tagged_name']:<22} ({e['id']})")
    if manual:
        print(f"\n{len(manual)} were added by this program but never "
              "renamed, they are NOT touched, delete them by hand:")
        for e in manual:
            print(f"  {e['name']:<22} ({e['id']})")
    if args.dry_run or not ready:
        return
    if not args.yes:
        if input(f"\nType {tag} to delete these {len(ready)} friends: "
                 ).strip().upper() != tag:
            sys.exit("aborted")
    rows = []
    ensure_ready()
    for i, e in enumerate(ready, start=1):
        r = Row(i, e["name"], e["id"])
        r.id, r.nickname, r.tagged = e["id"], e["nickname"], e["tagged_name"]
        rows.append(r)
        name = e["tagged_name"]
        try:
            if not name.startswith(tag + " "):
                raise UIError("recorded name does not start with the code")
            mw, sa, found = friend_rows(name)
            exact = exact_rows(found, name)
            if not exact:
                r.status = "missing"
                r.detail = ("no friend has this exact name, already deleted "
                            "or renamed by you; left alone")
            elif len(exact) > 1:
                r.status = "delete_failed"
                r.detail = f"{len(exact)} friends share this exact name, skipped"
            else:
                delete_friend(mw, sa, exact[0])
                _, _, left = friend_rows(name)
                if exact_rows(left, name):
                    r.status = "delete_failed"
                    r.detail = "still in the friends list after deleting"
                else:
                    r.status = "deleted"
                    ledger_update(tag, e["id"],
                                  deleted_at=datetime.now().isoformat(
                                      timespec="seconds"))
        except RestrictedError:
            raise
        except UIError as err:
            r.status, r.detail = "delete_failed", str(err)[:120]
            recover_main_window()
        print(f"  {name:<22} -> {r.status}")
        time.sleep(args.delay)
    sys.exit(print_summary(rows, write_report(rows, "cleanup"), True))


# ------------------------------------------------------------- subcommands

def cmd_check(args):
    rows, hdr = load_rows(args)
    print(f"columns detected: name='{hdr[0]}', id='{hdr[1]}'")
    sys.exit(print_summary(rows, write_report(rows, "check"), args.summary))


def cmd_doctor(args):
    ok = True
    print("app path: ", end="")
    p = Path("/Applications") / f"{APP_NAME}.app"
    print(p if p.exists() else f"NOT FOUND ({p})")
    ok &= p.exists()
    try:
        ui("ping")
        print("jxa engine: ok")
    except UIError as e:
        print(f"jxa engine: FAILED\n{e}")
        ok = False
    try:
        procs = ui("procs")
        print(f"automation permission: ok ({APP_NAME} "
              f"{'running' if APP_NAME in procs else 'not running'})")
        ws = ui("windows")
        print(f"accessibility permission: ok ({len(ws)} window(s) visible)")
    except UIPermissionError as e:
        print(f"permissions: FAILED\n{e}")
        ok = False
    except UIError as e:
        print(f"window check: {e}")
    if args.sheet:
        rows, hdr = load_rows(args)
        print(f"sheet: ok, {len(rows)} rows, name='{hdr[0]}', id='{hdr[1]}'")
    print("doctor:", "ok" if ok else "problems found")
    sys.exit(0 if ok else 1)


def cmd_inspect(args):
    if args.what == "ping":
        print(ui("ping"))
        return
    if args.what == "procs":
        print(json.dumps(ui("procs"), ensure_ascii=False, indent=1))
        return
    if args.what == "menus":
        for top, item in ui("menus"):
            print(f"{top:<12} | {item}")
    elif args.what == "windows":
        print(json.dumps(ui("windows"), ensure_ascii=False, indent=1))
    elif args.what == "dump":
        win = args.win if args.win is not None else "front"
        out = ui("dump", win=win, depth=args.depth)
        for e in out:
            pad = "  " * e["depth"]
            print(f"{pad}{e['role']}({e['sub']}) t='{e['title']}' "
                  f"v='{e['value'][:60]}' d='{e['desc']}' ph='{e['ph']}'")


def rows_from_report(path):
    rows = []
    with open(path, encoding="utf-8-sig") as f:
        for rec in csv.DictReader(f):
            r = Row(int(rec["row"]), rec["name"], rec["id_raw"])
            r.id, r.status = rec["id"], rec["status"]
            r.nickname, r.detail = rec["nickname"], rec["detail"]
            r.tagged = rec.get("tagged_name", "")
            rows.append(r)
    return rows


def load_or_retry(args, retry_statuses=("ui_lost", "add_failed")):
    if getattr(args, "retry_from", None):
        rows = rows_from_report(args.retry_from)
        n = 0
        for r in rows:
            if r.status in retry_statuses:
                r.status, r.detail, n = "ok", "", n + 1
        if not n:
            sys.exit("error: that report has no rows to retry "
                     f"({', '.join(retry_statuses)})")
        print(f"retrying {n} {'/'.join(retry_statuses)} rows from "
              f"{args.retry_from}, other rows are kept as they are")
        return rows
    rows, _ = load_rows(args)
    return rows


def cmd_lookup(args):
    rows = load_or_retry(args)
    rows = run_id_pass(rows, False, args.delay, args.limit, args.offset, args.debug)
    sys.exit(print_summary(rows, write_report(rows, "lookup")))


def cmd_add(args):
    tag = ask_tag(args.tag)
    rows = load_or_retry(args, ("ui_lost", "add_failed", "found"))
    n = len([r for r in rows if r.status == "ok"])
    confirm(f"This will ADD up to {n} people as KakaoTalk friends and rename "
            f"each NEW one to '{tag} <name>'.", args.yes)
    rows = run_id_pass(rows, True, args.delay, args.limit, args.offset,
                       args.debug, tag)
    rows = tag_new_friends(rows, tag, args.delay, args.debug)
    sys.exit(print_summary(rows, write_report(rows, "add")))


def members_from_rows(rows):
    """People to put in the room, by the name the picker shows. Someone whose
    profile name was never captured is never searched by the sheet name, that
    could pick a different person, so they are flagged for a manual invite."""
    out = []
    for r in rows:
        if r.status in ("added", "already_friend"):
            name = r.tagged or r.nickname
            if not name:
                r.status = "no_nickname"
                r.detail = "profile name unknown, invite this person by hand"
                continue
            out.append((name, r.id))
    return out


def cmd_create(args):
    rows = rows_from_report(args.from_report)
    members = members_from_rows(rows)
    if not members:
        sys.exit("error: the report has no added or already_friend rows")
    confirm(f"This will create chatroom '{args.room}' with {len(members)} "
            f"people and send the initial message.", args.yes)
    res = create_room(members, args.room, args.message, args.debug)
    finish_create(rows, res, args.room)


def finish_create(rows, res, room):
    by_id = {r.id: r for r in rows}
    for kid, v in res["selection"].items():
        if kid not in by_id:
            continue
        if v.startswith("select_failed"):
            by_id[kid].status = "select_failed"
            by_id[kid].detail = v
        elif v.startswith("ambiguous_name"):
            by_id[kid].status = "ambiguous_name"
            by_id[kid].detail = v
    n_sel = sum(1 for v in res["selection"].values() if v.startswith("selected"))
    print(f"\nroom: {n_sel}/{len(res['selection'])} members selected")
    if res["note"]:
        print(f"NOTE: {res['note']}")
    if not res["named"]:
        print(f"NOTE: could not set the room name automatically. "
              f"Rename it to '{room}' via Chats > Chatroom Settings.")
    print("initial message:", "sent" if res["sent"] else
          "NOT confirmed sent, check the room")
    sys.exit(print_summary(rows, write_report(rows, "create")))


def cmd_run(args):
    tag = ask_tag(args.tag)
    rows, hdr = load_rows(args)
    print(f"columns detected: name='{hdr[0]}', id='{hdr[1]}'")
    n = len([r for r in rows if r.status == "ok"])
    pre_flagged = [r for r in rows if r.status in FLAG_STATUSES]
    plan = (f"Plan: add {n} IDs as friends (new ones renamed '{tag} <name>'), "
            f"create chatroom '{args.room}', send the initial message.")
    if pre_flagged:
        plan += f"\n{len(pre_flagged)} rows are already flagged and will be skipped."
    confirm(plan, args.yes)
    rows = run_id_pass(rows, True, args.delay, args.limit, args.offset,
                       args.debug, tag)
    rows = tag_new_friends(rows, tag, args.delay, args.debug)
    members = members_from_rows(rows)
    if not members:
        print("\nnobody was added, skipping room creation")
        sys.exit(print_summary(rows, write_report(rows, "run")))
    try:
        res = create_room(members, args.room, args.message, args.debug)
    except UIError as e:
        print(f"\nroom creation failed: {e}", file=sys.stderr)
        sys.exit(print_summary(rows, write_report(rows, "run")))
    finish_create(rows, res, args.room)


def main():
    global APP_NAME
    p = argparse.ArgumentParser(
        description="Create a KakaoTalk chatroom from a Google Sheet of "
                    "(name, KakaoTalk ID).")
    p.add_argument("--app", default="KakaoTalk", help="app process name")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_source(sp, with_id=False):
        sp.add_argument("--sheet", help="Google Sheets URL")
        sp.add_argument("--csv", help="local CSV file instead of a sheet")
        sp.add_argument("--name-col", type=int, help="1-based name column")
        sp.add_argument("--id-col", type=int, help="1-based KakaoTalk ID column")
        if with_id:
            sp.add_argument("--id", help="single ID instead of a sheet")

    def add_pace(sp):
        sp.add_argument("--delay", type=float, default=3.0,
                        help="seconds between IDs (default 3)")
        sp.add_argument("--limit", type=int, help="only process N IDs")
        sp.add_argument("--offset", type=int, default=0,
                        help="skip the first N valid IDs")
        sp.add_argument("--debug", action="store_true",
                        help="write UI dumps to debug/ on failures")

    sp = sub.add_parser("check", help="parse the sheet, no KakaoTalk interaction")
    add_source(sp)
    sp.add_argument("--summary", action="store_true", help="counts and flags only")
    sp.set_defaults(fn=cmd_check)

    sp = sub.add_parser("doctor", help="check permissions and setup")
    add_source(sp)
    sp.set_defaults(fn=cmd_doctor)

    sp = sub.add_parser("inspect", help="dump KakaoTalk UI for calibration")
    sp.add_argument("what", choices=["ping", "procs", "menus", "windows", "dump"])
    sp.add_argument("--win", type=int, help="window index for dump")
    sp.add_argument("--depth", type=int, default=12)
    sp.set_defaults(fn=cmd_inspect)

    sp = sub.add_parser("lookup", help="search IDs only, adds nobody, flags invalid")
    add_source(sp, with_id=True)
    add_pace(sp)
    sp.add_argument("--retry-from",
                    help="re-run only the ui_lost rows of a previous report CSV")
    sp.set_defaults(fn=cmd_lookup)

    sp = sub.add_parser("add", help="add IDs as friends, flags invalid")
    add_source(sp, with_id=True)
    add_pace(sp)
    sp.add_argument("--retry-from",
                    help="re-run the ui_lost, add_failed and found rows of a previous report CSV")
    sp.add_argument("--yes", action="store_true", help="skip confirmation")
    sp.add_argument("--tag", help="program code, 3-4 letters (asked if omitted)")
    sp.set_defaults(fn=cmd_add)

    sp = sub.add_parser("create", help="create the room from an add/run report")
    sp.add_argument("--from-report", required=True, help="report CSV from add/run")
    sp.add_argument("--room", required=True, help="chatroom name")
    sp.add_argument("--message", required=True, help="initial message")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--debug", action="store_true")
    sp.set_defaults(fn=cmd_create)

    sp = sub.add_parser("run", help="add everyone, create the room, send message")
    add_source(sp)
    add_pace(sp)
    sp.add_argument("--room", required=True, help="chatroom name")
    sp.add_argument("--message", required=True, help="initial message")
    sp.add_argument("--yes", action="store_true")
    sp.add_argument("--tag", help="program code, 3-4 letters (asked if omitted)")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("cleanup", help="delete the friends a program added, "
                                        "after the program ends")
    sp.add_argument("--tag", help="program code (asked if omitted)")
    sp.add_argument("--dry-run", action="store_true",
                    help="only list who would be deleted")
    sp.add_argument("--delay", type=float, default=3.0)
    sp.add_argument("--yes", action="store_true", help="skip confirmation")
    sp.set_defaults(fn=cmd_cleanup)

    args = p.parse_args()
    APP_NAME = args.app
    try:
        args.fn(args)
    except UIPermissionError as e:
        sys.exit(f"\n{e}")
    except UIError as e:
        sys.exit(f"\nerror: {e}")


if __name__ == "__main__":
    main()
