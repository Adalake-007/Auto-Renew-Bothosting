#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, sys, time, json, random, shutil, requests, subprocess,ctypes
from seleniumbase import SB

# Windows 控制台默认 cp1252/GBK, 输出中文/emoji 会 UnicodeEncodeError; 强制 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 环境变量配置(可以直接私库在双引号里填写)
EMAIL         = os.environ.get("EMAIL", "")            # 邮箱, 账号密码登录和通知使用
PASSWORD      = os.environ.get("PASSWORD", "")         # 密码, 缓存 Cookie 失效时回退使用
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID", "")       # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN", "")     # TG bot token
COOKIE_FILE   = os.environ.get("COOKIE_FILE", ".cookie_cache/cookies.json").strip() or ".cookie_cache/cookies.json"  # Cookie 缓存路径 (不要提交到仓库)

BASE_URL = "https://bot-hosting.net"
COOKIE_HOST = "bot-hosting.net"

LOGIN_METHOD = ""   # 登录成功后记录: 缓存 Cookie 登录 / 账号密码登录
ACCOUNT_HINT = ""   # Cookie 缓存里记录的脱敏账号 (仅在没配 EMAIL 时用于通知显示)

if not (EMAIL and PASSWORD) and not os.path.exists(COOKIE_FILE):
    print("ℹ️ 未配置 EMAIL 和 PASSWORD 且没有 Cookie 缓存,脚本终止。")
    sys.exit(1)

# 发送tg通知
def send_telegram_message(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": message}, timeout=10)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 邮箱脱敏: 前 2 位 + **** + 最后 1 位 @ 域名, 例如 98****t@gmail.com
def mask_email(email: str) -> str:
    email = (email or "").strip()
    if not email:
        return "（未知账户）"
    if '@' not in email:
        return email[:2] + "****"
    name, domain = email.split('@', 1)
    if len(name) > 2:
        masked_local = f"{name[:2]}****{name[-1]}"
    elif len(name) == 2:
        masked_local = f"{name[0]}****{name[-1]}"
    elif name:
        masked_local = f"{name}****"
    else:
        masked_local = "****"
    return f"{masked_local}@{domain}"

# 通知格式 (对齐截图样式)
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "",
                        cooldown: str = "", login_method: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    masked_email = mask_email(EMAIL or ACCOUNT_HINT)
    method = login_method or LOGIN_METHOD or "—"

    lines = [
        "🇫🇮 Bot-hosting Pro 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
        f"🔐 登录方式: {method}",
    ]
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if cooldown:
        lines.append(f"🕒 可续期时间: {cooldown}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"🕒 登录时间: {now}")
    return "\n".join(lines)

# ---------- 基础工具 ----------
def js(sb, script, default=None, errors=None):
    """执行注入 JS; execute_script 失败时退回 sb.cdp.evaluate。"""
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default

# Turnstile 定位失败时的现场诊断快照
def diag_turnstile_dom(sb, errors=None):
    snap = js(sb, """
        var out = [];
        var ifr = document.querySelectorAll('iframe');
        out.push('top-doc iframes: ' + ifr.length);
        for (var i = 0; i < ifr.length; i++) {
            var r = ifr[i].getBoundingClientRect();
            out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) + ' src=' + (ifr[i].src || '').slice(0, 90));
        }
        var ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
        out.push('turnstile-ish elements: ' + ts.length);
        for (var j = 0; j < ts.length; j++) {
            var rr = ts[j].getBoundingClientRect();
            var cls = (typeof ts[j].className === 'string') ? ts[j].className : (ts[j].getAttribute('class') || '');
            out.push(' - ' + ts[j].tagName + ' class=' + cls + ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
        }
        out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
        return out.join('\\n');
    """, "")
    for line in str(snap).splitlines():
        print("   [diag] " + line)
    if errors:
        for err in errors:
            print("   [diag][exec-error] " + str(err)[:200])

# ---------- Turnstile 逻辑 (移植自 cloudflare-turnstile-skill/scripts/turnstile_solver.py) ----------
# 三级点击: OS级真实点击 > CDP坐标点击 > cdp.click_captcha; 以隐藏域 token 判定是否通过。
# 本机为 Windows + 175% DPI, Tier-1 坐标换算已按 devicePixelRatio 校正。

# Turnstile token（官方 JS 接口 或 表单隐藏域），未通过时为空串
TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

# 定位复选框组件, 返回其左缘 + 复选框中心处的视口坐标
TS_COORDS_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
var hr = hit.getBoundingClientRect();
if (hr.y < 0 || hr.y + hr.height > window.innerHeight) {
    try { hit.scrollIntoView({block: "center"}); } catch (e) {}
    hr = hit.getBoundingClientRect();
}
return {cx: Math.round(hr.x + %d), cy: Math.round(hr.y + hr.height / 2)};
"""

# 现场状态快照: iframe 是否可见/位置、容器尺寸、token 长度、窗口几何
TURNSTILE_STATE_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
var w = findWidget(document);
var ifr = null, ifrSrc = '';
if (w && w.tagName === 'IFRAME') {
    var wr = w.getBoundingClientRect();
    ifr = {x: Math.round(wr.x), y: Math.round(wr.y), w: Math.round(wr.width), h: Math.round(wr.height)};
    ifrSrc = (w.src || '').slice(0, 90);
}
var inp = document.querySelector('input[name="cf-turnstile-response"]');
var box = inp && inp.parentElement ? inp.parentElement.firstElementChild : null;
var allIfr = document.querySelectorAll('iframe').length;
var tok = '';
try { if (window.turnstile && window.turnstile.getResponse) tok = window.turnstile.getResponse() || ''; } catch (e) {}
if (!tok && inp) tok = inp.value || '';
// 组件外壳 (CF 渲染时创建, 300x72 左右); 即使 iframe 在 closed shadow root 里
// 看不到, 这个外壳也一定在, 用它判断组件是否已渲染。
var wrapRect = null;
if (inp && inp.parentElement) {
    var wr = inp.parentElement.getBoundingClientRect();
    wrapRect = {x: Math.round(wr.x), y: Math.round(wr.y), w: Math.round(wr.width), h: Math.round(wr.height)};
}
var env = {};
try {
    env.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    env.wd = navigator.webdriver;
    env.lang = navigator.language;
    env.focus = document.hasFocus();
    env.vis = document.visibilityState;
    var c = document.createElement('canvas');
    var g = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (g) {
        var d = g.getExtension('WEBGL_debug_renderer_info');
        env.gl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : 'webgl';
    } else { env.gl = 'none'; }
} catch (e) { env.err = String(e); }
return {iframe: ifr, iframeSrc: ifrSrc, iframes: allIfr,
        box: box ? [box.offsetWidth, box.offsetHeight, box.innerHTML.length] : null,
        present: !!inp, wrapRect: wrapRect,
        token: tok.length, ts: typeof window.turnstile,
        env: env,
        win: [window.screenX, window.screenY, window.outerHeight, window.innerHeight, window.devicePixelRatio]};
"""

def _cdp_turnstile_iframes(sb):
    """用 CDP 穿透 closed shadow root 找 Turnstile iframe (JS 看不到 closed shadow)。
    返回 [{src, box:[x,y,w,h]}] (视口 CSS 坐标); 失败返回 None。"""
    try:
        doc = sb.driver.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True})
    except Exception:
        return None
    out = []

    def walk(n):
        if n.get("nodeName") == "IFRAME":
            attrs = n.get("attributes") or []
            src = ""
            for i in range(0, len(attrs) - 1, 2):
                if attrs[i] == "src":
                    src = attrs[i + 1]
            if "cloudflare" in src or "challenge" in src:
                box = None
                try:
                    m = sb.driver.execute_cdp_cmd(
                        "DOM.getBoxModel", {"nodeId": n.get("nodeId")})["model"]["border"]
                    box = [round(m[0]), round(m[1]), round(m[2] - m[0]), round(m[5] - m[1])]
                except Exception:
                    pass
                out.append({"src": src[:110], "box": box,
                            "hasDoc": bool(n.get("contentDocument"))})
        for c in (n.get("children") or []):
            walk(c)
        for c in (n.get("shadowRoots") or []):
            walk(c)

    walk(doc.get("root", {}))
    return out


# ---------------- defaults (skill 调参项) ----------------
FIRST_WAIT = 8.0        # 首次点击前的等待秒数
CLICK_RETRY = 10.0      # 两次点击的基础间隔
CLICK_JITTER = 3.0      # 随机抖动, 避免点击节奏过于规律
XPAD = 30               # 组件左缘到复选框中心的像素偏移


def apply_timezone(sb, tz="Asia/Tokyo") -> None:
    """把浏览器时区对齐出口 IP (Tokyo), 避免 Turnstile 时区不一致判定。"""
    try:
        sb.driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
    except Exception:
        pass


# ---------- Google 广告弹窗 (点击外部续期按钮后偶发) ----------
# 关闭按钮在跨域广告 iframe 里 (interstitial_ad_frame), 顶层页面查不到, 必须切进 iframe 再点:
#   div#dismiss-button.close-button-outer[role="button"][aria-label="Close ad"]
#     > div#dismiss-button-element.close-button > div.continue-prompt-text "Close"
# 点最内层的 Close 文字 (事件冒泡到 #dismiss-button); 外层是横贯顶部的容器, 点它的中心点不到文字
AD_CLOSE_SELECTORS = ('.continue-prompt-text', '#dismiss-button-element', '#dismiss-button')
AD_CLOSE_XPATHS = ('//*[normalize-space(text())="Close"]', '//*[normalize-space(text())="Done"]')
_RECT_JS = "var r = arguments[0].getBoundingClientRect(); return [r.left, r.top, r.width, r.height];"

# 盖住视口中心 / 占视口一半以上的非 Turnstile iframe => 广告弹窗还在
AD_VIGNETTE_IFRAME_JS = """
var vw = window.innerWidth, vh = window.innerHeight;
var ifr = document.querySelectorAll('iframe');
for (var i = 0; i < ifr.length; i++) {
    var s = (ifr[i].src || '') + '|' + (ifr[i].id || '');
    if (s.indexOf('challenges.cloudflare.com') >= 0) continue;
    var r = ifr[i].getBoundingClientRect();
    var coversCenter = r.left <= vw / 2 && r.right >= vw / 2 && r.top <= vh / 2 && r.bottom >= vh / 2;
    if (coversCenter || (r.width >= vw / 2 && r.height >= vh / 2)) return true;
}
return false;
"""

# 广告专属的节点出现在顶层文档里 (不在 iframe 里的情况)
AD_VIGNETTE_NODE_JS = """
return document.querySelector('#dismiss-button, #dismiss-button-element, .continue-prompt-text') !== null;
"""


def is_ad_vignette(sb) -> bool:
    """页面上是否盖着广告弹窗 (只认可见的广告 iframe / 广告节点, 不看 URL hash -- 关闭后 hash 可能残留)"""
    for script in (AD_VIGNETTE_IFRAME_JS, AD_VIGNETTE_NODE_JS):
        try:
            if js(sb, script, False):
                return True
        except Exception:
            pass
    return False


def _ad_close_el(sb, generic=False):
    """当前文档里的广告 Close 按钮: 优先最内层的文字节点。
    返回 (元素, 视口坐标 [x, y, w, h], 命中的选择器) 或 (None, None, None)"""
    groups = [("css selector", s) for s in AD_CLOSE_SELECTORS]
    if generic:   # 其他样式的插页 (如 "Done" 按钮), 只认文字就是 Close/Done 的叶子节点
        groups += [("xpath", x) for x in AD_CLOSE_XPATHS]
    seen = set()
    cands = []
    for by, sel in groups:
        try:
            els = sb.driver.find_elements(by, sel)
        except Exception:
            continue
        for el in els:
            try:
                if not el.is_displayed():
                    continue
                r = sb.driver.execute_script(_RECT_JS, el)
            except Exception:
                continue
            if r and r[2] > 0 and r[3] > 0 and el.id not in seen:
                seen.add(el.id)
                cands.append((el, r, sel))
    if not cands:
        return None, None, None
    cands.sort(key=lambda t: t[1][2] * t[1][3])   # 面积从小到大: 最内层优先
    return cands[0]


def _click_ad_close(sb):
    """点一下广告的 Close (WebDriver 真实点击), 返回它在顶层视口里的坐标 [x, y]; 找不到返回 None。
    调用前后都在顶层文档里。"""
    pos = None
    # 1) Close 直接在顶层页面里
    try:
        el, r, where = _ad_close_el(sb)
        if el is not None:
            el.click()
            pos = [r[0] + r[2] / 2, r[1] + r[3] / 2, f"{where} (顶层页面)"]
    except Exception:
        pass
    # 2) Close 在广告 iframe 里 (跨域, 只能切进去): 最多看两层嵌套
    if pos is None:
        try:
            pos = _find_ad_close(sb, 0)
        finally:
            try:
                sb.switch_to_default_content()
            except Exception:
                pass
    return pos


def _find_ad_close(sb, depth):
    """在当前文档的各个大尺寸 iframe 里找广告 Close 并点击; 返回 Close 在当前文档视口里的坐标。
    返回时已切回当前文档。"""
    try:
        frames = sb.driver.find_elements("css selector", "iframe")
    except Exception:
        return None
    for f in frames:
        try:
            fr = sb.driver.execute_script(_RECT_JS, f)   # iframe 在当前文档里的位置
            if not fr or fr[2] < 200 or fr[3] < 100:     # 太小的不是广告弹窗
                continue
            sb.driver.switch_to.frame(f)
        except Exception:
            continue
        pos = None
        try:
            el, r, where = _ad_close_el(sb, generic=True)
            if el is not None:
                try:
                    el.click()
                except Exception:
                    pass
                pos = [fr[0] + r[0] + r[2] / 2, fr[1] + r[1] + r[3] / 2,
                       f"{where} (iframe 第 {depth + 1} 层)"]
            elif depth < 2:
                sub = _find_ad_close(sb, depth + 1)
                if sub:
                    pos = [fr[0] + sub[0], fr[1] + sub[1], sub[2]]
        finally:
            try:
                sb.driver.switch_to.parent_frame()
            except Exception:
                sb.driver.switch_to.default_content()
                return None
        if pos:
            return pos
    return None


def _uc_connected(sb) -> bool:
    """当前 WebDriver (chromedriver) 是否已连接。"""
    d = getattr(sb, "driver", None)
    if d is None:
        return False
    try:
        fn = getattr(d, "is_connected", None)
        if callable(fn):
            return bool(fn())
    except Exception:
        pass
    if hasattr(d, "_is_connected"):
        return bool(getattr(d, "_is_connected"))
    try:
        _ = d.window_handles
        return True
    except Exception:
        return False


def _uc_connect(sb) -> bool:
    """UC 模式下 sb.open() 之后 chromedriver 是断开的 (SeleniumBase 改走 CDP),
    直接调 sb.driver.xxx (切 iframe、读写 Cookie 等) 会连不上。这里先把它连上。
    返回调用前是否已连接 (True 表示本来就是连着的)。"""
    try:
        d = sb.driver
        if getattr(d, "_is_using_uc", None) and not _uc_connected(sb):
            d.connect()
            return False
    except Exception:
        pass
    return True


def _uc_disconnect(sb) -> None:
    """断开 chromedriver (恢复到 UC 的纯 CDP 状态); 失败忽略。"""
    try:
        sb.disconnect()
        return
    except Exception:
        pass
    try:
        sb.driver.disconnect()
    except Exception:
        pass


def _mouse_click(sb, x, y):
    """按顶层视口坐标做一次真实鼠标点击 (iframe 里的元素同样有效)"""
    try:
        sb.driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    except Exception:
        pass
    sb.driver.execute_cdp_cmd("Input.dispatchMouseEvent",
                              {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    sb.driver.execute_cdp_cmd("Input.dispatchMouseEvent",
                              {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})


def _wait_ad_gone(sb, secs=3.0) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if not is_ad_vignette(sb):
            return True
        time.sleep(0.4)
    return not is_ad_vignette(sb)


def close_ad_vignette(sb, attempts=3) -> bool:
    """盖着广告弹窗就点 Close 关掉; 没有弹窗直接返回 True。插页消失才算成功。"""
    if not is_ad_vignette(sb):
        return True
    # 切 iframe 必须走 WebDriver: 先连上 chromedriver, 结束后恢复原状态
    was_connected = _uc_connect(sb)
    try:
        return _close_ad_vignette(sb, attempts)
    finally:
        if not was_connected:
            try:
                sb.disconnect()
            except Exception:
                pass


def _close_ad_vignette(sb, attempts=3) -> bool:
    try:
        main = sb.driver.current_window_handle
    except Exception:
        main = None
    for i in range(attempts):
        try:
            sb.switch_to_default_content()
        except Exception:
            pass
        pos = None
        try:
            pos = _click_ad_close(sb)
        except Exception as e:
            print(f"⚠️ 点击广告 Close 出错: {type(e).__name__}: {str(e)[:80]}")
        if pos is not None:
            print(f"🖱️ 已点击广告弹窗的 Close ({pos[0]:.0f}, {pos[1]:.0f}) {pos[2] if len(pos) > 2 else ''}")
            if _wait_ad_gone(sb, 3):
                break
            # 元素点击没关掉: 弹窗还在, 在 Close 文字处再点一次真实鼠标
            try:
                _mouse_click(sb, pos[0], pos[1])
                print(f"🖱️ 坐标点击广告弹窗的 Close ({pos[0]:.0f}, {pos[1]:.0f})")
                if _wait_ad_gone(sb, 3):
                    break
            except Exception as e:
                print(f"⚠️ 鼠标点击失败: {e}")
        else:
            print("ℹ️ 广告弹窗里暂未找到 Close 按钮")
            if _wait_ad_gone(sb, 2):
                break
        if i < attempts - 1:
            print("⏳ 广告弹窗还没关掉 (Close 可能在进度条走完前无效), 重试...")
    if main is not None:
        _close_extra_tabs(sb, main)
    ok = not is_ad_vignette(sb)
    print("✅ 广告弹窗已关闭" if ok else "❌ 广告弹窗未能关闭")
    return ok


def _close_extra_tabs(sb, main):
    """误点到广告会开新标签页, 关掉多余的标签页并切回原页面"""
    try:
        handles = sb.driver.window_handles
    except Exception:
        return
    for h in handles:
        if h != main:
            try:
                sb.driver.switch_to.window(h)
                sb.driver.close()
            except Exception:
                pass
    try:
        sb.driver.switch_to.window(main)
    except Exception:
        pass


_AD_DIAG_JS = """
var out = [];
var ifr = document.querySelectorAll('iframe, fencedframe');
for (var i = 0; i < ifr.length; i++) {
    var r = ifr[i].getBoundingClientRect();
    out.push(ifr[i].tagName + ' ' + Math.round(r.width) + 'x' + Math.round(r.height)
             + ' id=' + (ifr[i].id || '').slice(0, 60) + ' src=' + (ifr[i].src || '').slice(0, 80));
}
return out.join('\\n');
"""


def _diag_ad(sb):
    """广告关不掉时打印现场: 页面上各个 iframe 的尺寸和来源"""
    for line in str(js(sb, _AD_DIAG_JS, "")).splitlines():
        print("   [ad-diag] " + line)


def ensure_no_ad(sb, renew_selector=None) -> bool:
    """点外部续期按钮后可能盖着 Google 广告弹窗: 检测到就点 Close 关掉, 没有就跳过。
    关不掉时刷新页面并重新点击续期按钮 (传了 renew_selector 才做)。"""
    for _ in range(3):
        if not is_ad_vignette(sb):
            return True
        print("🖼️ 检测到广告弹窗, 尝试点击 Close 关闭...")
        try:
            sb.save_screenshot("ad_vignette.png")   # 留档: 广告长什么样
        except Exception:
            pass
        if close_ad_vignette(sb):
            return True
        _diag_ad(sb)
        if not renew_selector:
            return False
        print("🔄 刷新页面并重新点击续期按钮...")
        try:
            sb.refresh()
            sb.wait_for_ready_state_complete()
        except Exception:
            pass
        sb.sleep(3)
        try:
            sb.click(renew_selector)
            sb.sleep(6)
        except Exception as e:
            print(f"⚠️ 重新点击续期按钮失败: {e}")
    return not is_ad_vignette(sb)


# ---------- 遮挡浮层清理 (隐私同意浮窗 / 底部 Google 广告锚定条) ----------
# 续期弹窗内有两类固定遮挡:
#   1) 左下角 "How your data is used" 隐私同意小卡片, 盖住 Turnstile 的 "Verify you are human" 复选框;
#   2) 贴在视口底部的 Google AdSense 锚定广告条 (带 v 折叠柄), 盖住 "Renew for X days" 提交按钮下半部。
# 只处理这两类浮层; 绝不隐藏/移除续期弹窗 (含 "Renew your Free plan" 文本的容器) 与
# challenges.cloudflare.com / .cf-turnstile / cf-turnstile-response 等 Turnstile 元素。

_OVERLAY_LIB_JS = r"""
var __bhvw = window.innerWidth, __bhvh = window.innerHeight;
var __BH_PROTECTED_TEXT = 'Renew your Free plan';
function __bhVis(el) {
    if (!el || el.nodeType !== 1) return false;
    try {
        var cs = window.getComputedStyle(el);
        if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0) return false;
        var r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    } catch (e) { return false; }
}
function __bhTurnstileInside(el) {
    try {
        if (el.closest && el.closest('.cf-turnstile, [id*="cf-chl"], [class*="turnstile"]')) return true;
        if (el.querySelector && el.querySelector('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, input[name="cf-turnstile-response"]')) return true;
    } catch (e) {}
    return false;
}
function __bhProtected(el) {
    // 只按元素自身子树判断: 含 "Renew your Free plan" 的续期弹窗, 或含 Turnstile iframe/输入框, 一律不碰
    if (!el) return true;
    try { if ((el.innerText || '').indexOf(__BH_PROTECTED_TEXT) >= 0) return true; } catch (e) {}
    return __bhTurnstileInside(el);
}
function __bhCollectAll() {
    var out = [];
    var root = document.documentElement || document.body;
    if (!root) return out;
    // 从 documentElement 开始扫描: AdSense 锚定条有时挂在 <html> 下而不是 <body> 内
    var nodes = root.querySelectorAll('*');
    for (var i = 0; i < nodes.length; i++) {
        out.push(nodes[i]);
        try {
            if (nodes[i].shadowRoot) {
                var sn = nodes[i].shadowRoot.querySelectorAll('*');
                for (var j = 0; j < sn.length; j++) out.push(sn[j]);
            }
        } catch (e) {}
    }
    return out;
}
function __bhFindCloseIn(card) {
    if (!__bhVis(card)) return null;
    var cr = card.getBoundingClientRect();
    var nodes = card.querySelectorAll('button, a, [role="button"], [aria-label], [title], span, div, svg');
    var cands = [];
    for (var i = 0; i < nodes.length; i++) {
        var e = nodes[i];
        if (!__bhVis(e)) continue;
        var tag = e.tagName, role = e.getAttribute('role') || '';
        var clickable = (tag === 'BUTTON' || tag === 'A' || role === 'button' || e.hasAttribute('aria-label') || e.hasAttribute('title'));
        if (!clickable) continue;
        var er = e.getBoundingClientRect();
        var aria = ((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('title') || '')).toLowerCase();
        var txt = (e.textContent || '').trim();
        var looksClose = /close|dismiss|hide|关闭/.test(aria) || txt === '×' || txt === '✕' || txt === '✖' || txt === 'X' || txt === 'x';
        var relx = (er.left + er.width / 2 - cr.left) / Math.max(cr.width, 1);
        var rely = (er.top + er.height / 2 - cr.top) / Math.max(cr.height, 1);
        var topRightBtn = (tag === 'BUTTON' || role === 'button') && relx > 0.55 && rely < 0.45 && er.width <= 70 && er.height <= 70;
        if (!looksClose && !topRightBtn) continue;
        if (__bhProtected(e)) continue;
        var score = (looksClose ? 0 : 2) + (topRightBtn ? 0 : 1) + (tag === 'BUTTON' ? 0 : 0.5);
        cands.push({el: e, score: score, area: er.width * er.height, tag: tag, aria: aria.trim().slice(0, 40), txt: txt.slice(0, 20), relx: Math.round(relx * 100) / 100, rely: Math.round(rely * 100) / 100});
    }
    if (!cands.length) return null;
    cands.sort(function (a, b) { return a.score - b.score || a.area - b.area; });
    return cands[0];
}
function __bhPickPrivacyCard(textEl) {
    var cur = textEl, best = textEl;
    for (var d = 0; d < 14 && cur; d++) {
        if (__bhProtected(cur)) break;
        var r = cur.getBoundingClientRect();
        if (r.width > __bhvw * 0.72 || r.height > __bhvh * 0.72) break;
        if (r.width >= 80 && r.height >= 30) best = cur;
        var cs = window.getComputedStyle(cur);
        if ((cs.position === 'fixed' || cs.position === 'absolute') && __bhFindCloseIn(cur)) break;
        cur = cur.parentElement;
    }
    return best;
}
function __bhFindPrivacyTextEls() {
    var phrase = 'How your data is used';
    var els = __bhCollectAll();
    var out = [];
    for (var i = 0; i < els.length; i++) {
        var el = els[i];
        if (el === document.body || el === document.documentElement) continue;
        if (!__bhVis(el)) continue;
        var t = '';
        try { t = el.innerText || el.textContent || ''; } catch (e) {}
        if (t.indexOf(phrase) < 0) continue;
        if (__bhProtected(el)) continue;
        var r = el.getBoundingClientRect();
        if (r.width >= __bhvw * 0.9 && r.height >= __bhvh * 0.9) continue;
        out.push({el: el, area: r.width * r.height});
    }
    out.sort(function (a, b) { return a.area - b.area; });
    return out;
}
function __bhIsBottomAnchor(el) {
    if (!el || el.nodeType !== 1 || !__bhVis(el)) return false;
    if (__bhProtected(el)) return false;
    var r = el.getBoundingClientRect();
    if (r.width <= __bhvw * 0.5) return false;
    if (r.height < 25 || r.height > __bhvh * 0.5) return false;
    if (__bhvh - r.bottom > 6) return false;
    var cs = window.getComputedStyle(el);
    var cls = (typeof el.className === 'string') ? el.className : (el.getAttribute('class') || '');
    var id = el.id || '';
    var tag = el.tagName;
    var styleAttr = el.getAttribute('style') || '';
    var anchorAttr = el.getAttribute('data-anchor-status') || '';
    var lower = (id + ' ' + cls + ' ' + anchorAttr + ' ' + styleAttr).toLowerCase();
    var isFixed = cs.position === 'fixed';
    var explicitIns = (tag === 'INS') && /adsbygoogle/i.test(cls) && (anchorAttr === 'displayed' || el.getAttribute('data-anchor-shown') === 'true' || lower.indexOf('bottom') >= 0);
    if (!(isFixed || explicitIns)) return false;
    var sig = '';
    try { sig = ((el.innerHTML || '').slice(0, 4000)).toLowerCase(); } catch (e) {}
    var looksGoogle = /adsbygoogle|pagead|googlesyndication|aswift|grippy/.test(lower + ' ' + sig);
    var knownAnchor = /anchor|grippy|google-anno|google_ads|google-ads/.test(lower);
    return explicitIns || looksGoogle || knownAnchor;
}
function __bhFindBottomAnchors() {
    var els = __bhCollectAll();
    var found = [];
    for (var i = 0; i < els.length; i++) {
        if (__bhIsBottomAnchor(els[i])) found.push(els[i]);
    }
    // 兜底: 不依赖广告特征 —— 任何贴底、宽度过半、高度不到半屏,
    // 并且实际压住续期弹窗主按钮的可见非保护元素, 都算底部遮挡容器
    var __btn = null;
    try {
        var __btns = document.querySelectorAll('[role="dialog"] button.btn-primary, dialog button.btn-primary');
        for (var __bi = 0; __bi < __btns.length; __bi++) {
            if (__bhVis(__btns[__bi]) && !__bhProtected(__btns[__bi])) { __btn = __btns[__bi]; break; }
        }
    } catch (e) {}
    if (__btn) {
        var __br = __btn.getBoundingClientRect();
        for (var __j = 0; __j < els.length; __j++) {
            var __e = els[__j];
            if (!__bhVis(__e) || __bhProtected(__e)) continue;
            if (found.indexOf(__e) >= 0) continue;
            if (__e === __btn || __e.contains(__btn) || __btn.contains(__e)) continue;
            var __r = __e.getBoundingClientRect();
            if (__r.width <= __bhvw * 0.5) continue;
            if (__r.height < 25 || __r.height > __bhvh * 0.5) continue;
            if (__r.bottom < __bhvh - 6) continue;
            var __overlap = !(__r.right <= __br.left || __r.left >= __br.right || __r.bottom <= __br.top || __r.top >= __br.bottom);
            if (__overlap) found.push(__e);
        }
    }
    var out = [];
    for (var j = 0; j < found.length; j++) {
        var nested = false;
        for (var k = 0; k < found.length; k++) {
            if (j !== k && found[k] !== found[j] && found[k].contains(found[j])) { nested = true; break; }
        }
        if (!nested) out.push(found[j]);
    }
    return out;
}
"""

_PRIVACY_CLOSE_BODY_JS = r"""
var __textEls = __bhFindPrivacyTextEls();
var __out = {found: false, clicked: false};
if (!__textEls.length) return JSON.stringify(__out);
__out.found = true;
var __card = __bhPickPrivacyCard(__textEls[0].el);
if (!__card) return JSON.stringify(__out);
var __cr = __card.getBoundingClientRect();
__out.card = {w: Math.round(__cr.width), h: Math.round(__cr.height), x: Math.round(__cr.left), y: Math.round(__cr.top)};
try { __card.setAttribute('data-bh-overlay', 'privacy'); } catch (e) {}
var __cb = __bhFindCloseIn(__card);
if (__cb) {
    __out.close = {tag: __cb.tag, aria: __cb.aria, txt: __cb.txt, relx: __cb.relx, rely: __cb.rely};
    try {
        if (typeof __cb.el.click === 'function') __cb.el.click();
        else __cb.el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
        __out.clicked = true;
    } catch (e) { __out.clickError = String(e).slice(0, 80); }
}
return JSON.stringify(__out);
"""

_PRIVACY_HIDE_BODY_JS = r"""
var __cards = [];
function __addCard(c) { if (c && __cards.indexOf(c) < 0 && __bhVis(c) && !__bhProtected(c)) __cards.push(c); }
try {
    var __tagged = document.querySelectorAll('[data-bh-overlay="privacy"]');
    for (var __i = 0; __i < __tagged.length; __i++) __addCard(__tagged[__i]);
} catch (e) {}
var __textEls2 = __bhFindPrivacyTextEls();
if (__textEls2.length) __addCard(__bhPickPrivacyCard(__textEls2[0].el));
var __hidden = 0;
for (var __j = 0; __j < __cards.length; __j++) {
    try {
        __cards[__j].style.setProperty('display', 'none', 'important');
        __cards[__j].style.setProperty('pointer-events', 'none', 'important');
        __hidden++;
    } catch (e) {}
}
var __remaining = __bhFindPrivacyTextEls().length;
return JSON.stringify({hidden: __hidden, remaining: __remaining});
"""

_AD_ANCHOR_COLLAPSE_BODY_JS = r"""
var __anchors = __bhFindBottomAnchors();
var __out = {found: false, count: 0, clicked: false, how: ''};
if (!__anchors.length) return JSON.stringify(__out);
__out.found = true;
__out.count = __anchors.length;
var __det = [];
for (var __i = 0; __i < __anchors.length; __i++) {
    var __a = __anchors[__i];
    var __ar = __a.getBoundingClientRect();
    __det.push({tag: __a.tagName, id: (__a.id || '').slice(0, 40), cls: (typeof __a.className === 'string' ? __a.className : '').slice(0, 60), w: Math.round(__ar.width), h: Math.round(__ar.height)});
    if (__out.clicked) continue;
    var __btn = null;
    try {
        var __gs = __a.querySelectorAll('.grippy-host, [class*="grippy"]');
        for (var __j = 0; __j < __gs.length; __j++) { if (__bhVis(__gs[__j]) && !__bhProtected(__gs[__j])) { __btn = __gs[__j]; break; } }
    } catch (e) {}
    if (!__btn) {
        try {
            var __gg = document.querySelectorAll('.grippy-host, [class*="grippy"]');
            for (var __g = 0; __g < __gg.length; __g++) {
                if (!__bhVis(__gg[__g]) || __bhProtected(__gg[__g])) continue;
                var __gr = __gg[__g].getBoundingClientRect();
                if (__gr.top > __bhvh * 0.45) { __btn = __gg[__g]; break; }
            }
        } catch (e) {}
    }
    if (!__btn) {
        try {
            var __btns = __a.querySelectorAll('button, [role="button"], [aria-label]');
            for (var __b = 0; __b < __btns.length; __b++) {
                if (!__bhVis(__btns[__b]) || __bhProtected(__btns[__b])) continue;
                var __t = ((__btns[__b].getAttribute('aria-label') || '') + ' ' + (__btns[__b].getAttribute('title') || '') + ' ' + (__btns[__b].textContent || '')).toLowerCase();
                if (/close|hide|collapse|dismiss|收起|关闭/.test(__t)) { __btn = __btns[__b]; break; }
            }
        } catch (e) {}
    }
    if (__btn) {
        try {
            var __bc = (typeof __btn.className === 'string') ? __btn.className : '';
            if (typeof __btn.click === 'function') __btn.click();
            else __btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
            __out.clicked = true;
            __out.how = (__bc ? __bc.slice(0, 40) : __btn.tagName);
        } catch (e) { __out.clickError = String(e).slice(0, 80); }
    }
}
__out.details = __det;
return JSON.stringify(__out);
"""

_AD_ANCHOR_HIDE_BODY_JS = r"""
var __anchors = __bhFindBottomAnchors();
var __hidden = 0;
var __det = [];
for (var __i = 0; __i < __anchors.length; __i++) {
    var __a = __anchors[__i];
    try {
        var __r = __a.getBoundingClientRect();
        __det.push({tag: __a.tagName, w: Math.round(__r.width), h: Math.round(__r.height)});
        __a.style.setProperty('display', 'none', 'important');
        __a.style.setProperty('pointer-events', 'none', 'important');
        __hidden++;
    } catch (e) {}
}
try {
    var __gg = document.querySelectorAll('.grippy-host, [class*="grippy"]');
    for (var __g = 0; __g < __gg.length; __g++) {
        var __ge = __gg[__g];
        if (!__bhVis(__ge) || __bhProtected(__ge)) continue;
        var __gr = __ge.getBoundingClientRect();
        if (__gr.top <= __bhvh * 0.45) continue;
        __ge.style.setProperty('display', 'none', 'important');
        __ge.style.setProperty('pointer-events', 'none', 'important');
        __hidden++;
    }
} catch (e) {}
var __remaining = __bhFindBottomAnchors().length;
return JSON.stringify({hidden: __hidden, remaining: __remaining, details: __det});
"""


def _overlay_js_json(sb, body_js):
    """执行遮挡层清理 JS, 返回解析后的 JSON 字典; 失败返回 {}。"""
    try:
        raw = js(sb, _OVERLAY_LIB_JS + "\n" + body_js, None)
    except Exception:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def dismiss_blocking_overlays(sb, tag="") -> dict:
    """关掉/隐藏遮挡续期弹窗的两类浮层: 隐私同意浮窗与底部 Google 广告锚定条。
    安全约束: 绝不触碰含 "Renew your Free plan" 的续期弹窗, 也不碰任何 Turnstile 元素。"""
    prefix = f"[{tag}] " if tag else ""
    res = {"privacy_found": False, "privacy_closed": False, "privacy_hidden": False,
           "ad_found": 0, "ad_collapsed": False, "ad_hidden": 0}
    try:
        # 1) "How your data is used" 隐私弹窗: 先点关闭按钮; 还可见就隐藏其卡片容器
        info = _overlay_js_json(sb, _PRIVACY_CLOSE_BODY_JS)
        if info.get("found"):
            res["privacy_found"] = True
            card = info.get("card") or {}
            if info.get("clicked"):
                print(f"🧹 {prefix}检测到隐私弹窗 'How your data is used' ({card.get('w')}x{card.get('h')}), 已点击关闭按钮")
                time.sleep(0.8)
            else:
                print(f"🧹 {prefix}检测到隐私弹窗 'How your data is used' ({card.get('w')}x{card.get('h')}), 未找到关闭按钮")
            hide = _overlay_js_json(sb, _PRIVACY_HIDE_BODY_JS)
            if hide.get("hidden"):
                res["privacy_hidden"] = True
                print(f"🧹 {prefix}隐私弹窗仍可见, 已隐藏其卡片容器 ({hide.get('hidden')} 个, display:none + pointer-events:none)")
            elif hide.get("remaining"):
                print(f"⚠️ {prefix}隐私弹窗仍未能关闭/隐藏")
            elif info.get("clicked"):
                res["privacy_closed"] = True
                print(f"✅ {prefix}隐私弹窗已关闭")
            else:
                res["privacy_closed"] = True
    except Exception as e:
        print(f"⚠️ {prefix}清理隐私弹窗异常: {type(e).__name__}")
    try:
        # 2) 底部 Google 广告锚定条: 先点 grippy 折叠柄; 还贴着底就隐藏容器
        ad = _overlay_js_json(sb, _AD_ANCHOR_COLLAPSE_BODY_JS)
        if ad.get("found"):
            res["ad_found"] = int(ad.get("count") or 0)
            if ad.get("clicked"):
                res["ad_collapsed"] = True
                print(f"🧹 {prefix}检测到 {ad.get('count', 0)} 个底部 Google 广告锚定条, 已点击折叠按钮 ({ad.get('how', '')})")
                time.sleep(0.8)
            else:
                print(f"🧹 {prefix}检测到 {ad.get('count', 0)} 个底部 Google 广告锚定条, 未见折叠按钮")
            adhide = _overlay_js_json(sb, _AD_ANCHOR_HIDE_BODY_JS)
            if adhide.get("hidden"):
                res["ad_hidden"] = int(adhide.get("hidden") or 0)
                print(f"🧹 {prefix}底部广告条仍遮挡, 已隐藏 {adhide.get('hidden')} 个容器 (display:none + pointer-events:none)")
            elif adhide.get("remaining"):
                print(f"⚠️ {prefix}底部广告条仍未能隐藏")
            elif ad.get("clicked"):
                print(f"✅ {prefix}底部广告条已折叠")
    except Exception as e:
        print(f"⚠️ {prefix}清理底部广告条异常: {type(e).__name__}")
    if not res["privacy_found"] and not res["ad_found"]:
        print(f"✅ {prefix}未发现遮挡浮层 (隐私弹窗/底部广告条)")
    return res


# ---------- Cookie 缓存登录 ----------
# 登录成功后把 bot-hosting.net 的 Cookie 存到 COOKIE_FILE (默认 .cookie_cache/cookies.json),
# 下次运行先带着缓存 Cookie 直接打开账单页, 有效就跳过登录页和第 1 道 Turnstile;
# 文件缺失/失效/过期时回退 EMAIL + PASSWORD 登录。任何日志都不打印 Cookie 值。
COOKIE_ALLOWED_KEYS = ("name", "value", "path", "domain", "secure", "httpOnly", "expiry", "sameSite")


def _sanitize_cookie(c) -> dict:
    """只保留 WebDriver add_cookie 接受的字段。"""
    if not isinstance(c, dict):
        return {}
    out = {}
    for k in COOKIE_ALLOWED_KEYS:
        if k in c and c[k] is not None:
            out[k] = c[k]
    if not out.get("name") or out.get("value") is None:
        return {}
    if "expiry" in out:
        try:
            out["expiry"] = int(float(out["expiry"]))
        except Exception:
            out.pop("expiry", None)
    if out.get("sameSite") not in ("Strict", "Lax", "None"):
        out.pop("sameSite", None)
    out["domain"] = str(out.get("domain") or "")
    if not out.get("path"):
        out["path"] = "/"
    return out


def _cookie_domain_matches(cookie: dict, host: str) -> bool:
    d = str(cookie.get("domain") or "").lstrip(".").lower()
    host = (host or "").lower()
    return bool(d) and (host == d or host.endswith("." + d))


def _cookie_expired(cookie: dict, now: float = None) -> bool:
    exp = cookie.get("expiry")
    if exp is None:
        return False
    try:
        return float(exp) <= (now if now is not None else time.time())
    except Exception:
        return False


def load_cookie_cache(cookie_file: str, host: str):
    """读取 Cookie 缓存, 只返回属于 host 且未过期的条目。任何情况下都不打印 Cookie 值。"""
    global ACCOUNT_HINT
    try:
        if not cookie_file or not os.path.exists(cookie_file):
            return []
        with open(cookie_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data.get("cookies") or []
            account = data.get("account") or ""
            if account and not ACCOUNT_HINT:
                ACCOUNT_HINT = str(account)
        elif isinstance(data, list):
            raw = data
        else:
            return []
        out, now = [], time.time()
        for c in raw:
            cc = _sanitize_cookie(c)
            if not cc or not _cookie_domain_matches(cc, host):
                continue
            if _cookie_expired(cc, now):
                continue
            out.append(cc)
        return out
    except Exception as e:
        print(f"⚠️ 读取 Cookie 缓存失败: {type(e).__name__}")
        return []


def save_cookie_cache(sb, cookie_file: str, host: str) -> bool:
    """把浏览器里属于 host 的 Cookie 原子写回缓存文件 (临时文件 + os.replace)。不打印 Cookie 值。"""
    if not cookie_file:
        return False
    was_connected = _uc_connect(sb)
    try:
        raw = sb.driver.get_cookies() or []
    except Exception as e:
        print(f"⚠️ 读取浏览器 Cookie 失败: {type(e).__name__}")
        return False
    finally:
        if not was_connected:
            _uc_disconnect(sb)
    now = time.time()
    cookies = []
    for c in raw:
        cc = _sanitize_cookie(c)
        if not cc or not _cookie_domain_matches(cc, host):
            continue
        if _cookie_expired(cc, now):
            continue
        cookies.append(cc)
    if not cookies:
        print("⚠️ 当前没有可保存的 Cookie")
        return False
    tmp = ""
    try:
        parent = os.path.dirname(os.path.abspath(cookie_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "version": 1,
            "host": host,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now + 8 * 3600)),
            "account": mask_email(EMAIL),   # 只存脱敏账号, 不存原文
            "cookies": cookies,
        }
        tmp = f"{cookie_file}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, cookie_file)
        print(f"🍪 已保存 Cookie 缓存 ({len(cookies)} 条 → {cookie_file})")
        return True
    except Exception as e:
        print(f"⚠️ 写入 Cookie 缓存失败: {type(e).__name__}")
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def apply_cookies_to_browser(sb, cookies) -> int:
    """把缓存 Cookie 写进浏览器 (需先打开目标域名的页面); 返回成功写入条数。"""
    if not cookies:
        return 0
    was_connected = _uc_connect(sb)
    added = 0
    try:
        for c in cookies:
            try:
                sb.driver.add_cookie(c)
                added += 1
            except Exception as e:
                print(f"⚠️ 写入 Cookie 失败: {c.get('name')} ({type(e).__name__})")
    except Exception as e:
        print(f"⚠️ 写入 Cookie 异常: {type(e).__name__}")
    finally:
        if not was_connected:
            _uc_disconnect(sb)
    return added


def clear_browser_cookies(sb) -> None:
    """清掉当前浏览器里的 Cookie (回退账号密码登录前调用, 避免失效会话干扰)。"""
    was_connected = _uc_connect(sb)
    try:
        sb.driver.delete_all_cookies()
    except Exception:
        pass
    finally:
        if not was_connected:
            _uc_disconnect(sb)


def is_logged_in_billings(sb, url: str) -> bool:
    """是否已登录并停在账单页: URL 在 /dash/billings (未跳 /login) 且页面没有登录表单。"""
    if not url:
        return False
    low = url.lower()
    if "/dash/billings" not in low or "/login" in low or "error=" in low:
        return False
    try:
        has_login_form = js(sb, "return !!(document.querySelector('input[type=\"email\"]') || document.querySelector('input[type=\"password\"]'));", False)
    except Exception:
        has_login_form = False
    return not has_login_form


def save_cookie_cache_safe(sb) -> None:
    try:
        save_cookie_cache(sb, COOKIE_FILE, COOKIE_HOST)
    except Exception as e:
        print(f"⚠️ 保存 Cookie 缓存异常: {type(e).__name__}")


def wait_turnstile_present(sb, timeout=12, interval=1.0) -> bool:
    """Turnstile 脚本异步渲染, 轮询等待组件出现。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        time.sleep(interval)
    return False


def turnstile_token(sb) -> str:
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def _activate_window():
    """聚焦浏览器窗口, 保证合成点击落在页面里 (仅 X11 需要)。"""
    import shutil, subprocess
    if os.name == "nt" or not shutil.which("xdotool"):
        return
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                               capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                               timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"],
                       timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _windows_mouse_click(x: int, y: int) -> bool:
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        user32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        return True
    except Exception:
        return False


def _os_click(x: int, y: int) -> bool:
    """OS 级真实鼠标点击, 对 Turnstile 最可靠; 返回是否真的发出点击。"""
    import shutil, subprocess
    if os.name == "nt":
        return _windows_mouse_click(x, y)
    if not shutil.which("xdotool"):
        return False
    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))],
                       timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        r = subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        try:
            return os.system(f"xdotool mousemove {int(x)} {int(y)} click 1 2>/dev/null") == 0
        except Exception:
            return False


def _click_turnstile(sb, locate_timeout=10, xpad=XPAD) -> bool:
    """Tier 1: 视口坐标换算成屏幕坐标后 OS 级点击 (含 DPI 缩放校正)。"""
    coords = None
    errors = []
    deadline = time.time() + locate_timeout
    while time.time() < deadline:
        coords = js(sb, TS_COORDS_JS % xpad, None, errors)
        if coords:
            break
        time.sleep(1)
    if not coords:
        print("⚠️ 无法定位 Turnstile 坐标, 打印现场诊断:")
        diag_turnstile_dom(sb, errors)
        return False

    try:
        wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                    " window.outerHeight + '|' + window.innerHeight + '|' +"
                    " (window.devicePixelRatio || 1);", "")
        parts = str(wi).split("|")
        sx, sy = int(parts[0] or 0), int(parts[1] or 0)
        bar = int(parts[2] or 800) - int(parts[3] or 768)   # 浏览器边框高度
        dpr = float(parts[4] or 1) or 1.0
        # screenX/Y 与 client 坐标同处 CSS 像素空间; 进程 DPI-unaware 时
        # SetCursorPos 也按逻辑坐标处理, 直接用 CSS 坐标相加即可。
        ax = int(coords["cx"]) + sx
        ay = int(coords["cy"]) + sy + bar
        print(f"🖱️ 底层点击 Turnstile ({ax}, {ay}) [dpr={dpr}]")
        _os_click(ax, ay)
        time.sleep(3)
        return True
    except Exception as e:
        print(f"⚠️ 底层点击失败: {e}")
        return False


def click_turnstile(sb, tier=0, locate_timeout=10, xpad=XPAD) -> bool:
    """单次点击尝试, 按 tier 轮换方式 (每轮只点一次, 不连点, 避免打断验证):
    0: driver.uc_gui_click_captcha() —— SeleniumBase 官方 UC 方案 (pyautogui 真实点击)
    1: sb.cdp.solve_captcha()        —— CDP 可信点击
    2: OS 级坐标点击 (Windows ctypes / Linux xdotool, 含 dpr 校正)
    3: sb.cdp.click_captcha()        —— 兜底
    返回是否真的发出了点击 (token 是否出现由外层轮询判断)。
    """
    drv = getattr(sb, "driver", None)
    cdp = getattr(sb, "cdp", None)

    if tier == 0:
        if drv is not None and hasattr(drv, "uc_gui_click_captcha"):
            try:
                print("🖱️ 调用 driver.uc_gui_click_captcha() ...")
                drv.uc_gui_click_captcha()
                return True
            except Exception as e:
                print(f"⚠️ uc_gui_click_captcha 出错: {e}")
        return False

    if tier == 1:
        if cdp is not None and hasattr(cdp, "solve_captcha"):
            try:
                print("🖱️ 调用 sb.cdp.solve_captcha() ...")
                cdp.solve_captcha()
                return True
            except Exception as e:
                print(f"⚠️ solve_captcha 出错: {e}")
        return False

    if tier == 2:
        if _click_turnstile(sb, locate_timeout=locate_timeout, xpad=xpad):
            return True
        return False

    if tier == 3:
        if cdp is not None and hasattr(cdp, "click_captcha"):
            try:
                print("🖱️ 调用 sb.cdp.click_captcha() ...")
                cdp.click_captcha()
                return True
            except Exception as e:
                print(f"⚠️ click_captcha 出错: {e}")
        return False
    return False


def solve_turnstile(sb, timeout=120, tag="Turnstile", first_wait=FIRST_WAIT,
                    click_retry=CLICK_RETRY, click_jitter=CLICK_JITTER, xpad=XPAD) -> bool:
    """轮询 token; 每轮最多点一次, 轮换 4 种点击方式; 点击后等满一轮看 token。
    组件不可见 (invisible/managed 模式) 时不点击, 只等 token 自动出现。
    """
    if turnstile_token(sb):
        return True

    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    attempts = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            print(f"✅ {tag}已通过(已获取 token)")
            return True
        if time.time() >= next_click:
            clicks += 1
            apply_timezone(sb)  # 时区覆盖可能在点击/重连后丢失, 每轮重设
            if is_ad_vignette(sb):   # 广告弹窗盖住验证框时先关掉
                ensure_no_ad(sb)
            dismiss_blocking_overlays(sb, tag=f"{tag}第{clicks}轮")   # 每轮都清掉挡住复选框的隐私浮窗/底部广告条
            st = js(sb, TURNSTILE_STATE_JS, {}) or {}
            print(f"🔎 第 {clicks} 轮状态: present={st.get('present')} iframe={st.get('iframe')} "
                  f"wrap={st.get('wrapRect')} box={st.get('box')} token={st.get('token')} "
                  f"ts={st.get('ts')} win={st.get('win')} env={st.get('env')}")
            cdp_ifr = _cdp_turnstile_iframes(sb)
            if cdp_ifr is not None:
                print(f"🔎 CDP 穿透 iframe: {cdp_ifr}")
            if st.get("present") or st.get("iframe"):
                tier = attempts % 4
                attempts += 1
                print(f"🖱️ 第 {clicks} 次点击 Turnstile 验证框 (方式 {tier + 1}/4)...")
                click_turnstile(sb, tier=tier, xpad=xpad)
                try:
                    sb.save_screenshot("turnstile_debug.png")
                    time.sleep(1.5)
                    sb.save_screenshot("turnstile_after.png")
                except Exception:
                    pass
            else:
                print(f"⏳ {tag}组件尚未渲染, 不点击, 等待 token...")
            next_click = time.time() + click_retry + random.uniform(0, click_jitter)
        time.sleep(2)
    ok = bool(turnstile_token(sb))
    print(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}")
    return ok


def handle_turnstile(sb, timeout=120, tag="Turnstile") -> bool:
    print("🛡️ 处理 Turnstile 验证...")
    return solve_turnstile(sb, timeout=timeout, tag=tag, first_wait=FIRST_WAIT)
# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = None
    if proxy_server:
        proxies = {"http": proxy_server, "https": proxy_server}
    response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
    response.raise_for_status()
    return response.text.strip()

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except:
        return countdown_str

# 归一化日期为 YYYY/MM/DD
def normalize_date(date_str: str) -> str:
    parts = date_str.split('/')
    if len(parts) == 3:
        if len(parts[2]) == 4:   # MM/DD/YYYY
            return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
        if len(parts[0]) == 4:   # YYYY/MM/DD
            return f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
    return date_str

DATE_RE = r"(\d{4}/\d{1,2}/\d{1,2}|\d{1,2}/\d{1,2}/\d{4})"

# 获取过期日期
DATE_RE = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
def extract_expiry_date(page_source: str) -> str:
    patterns = [
        r"[Ee]xpires\s*[:\-]?\s*" + DATE_RE,   # 优先匹配包含 "Expires" 的
        DATE_RE,                                # 兜底匹配
    ]
    
    for pattern in patterns:
        match = re.search(pattern, page_source)
        if match:
            # match.group(1) 现在能准确拿到完整的日期字符串
            return normalize_date(match.group(1))
            
    return None

# 优先从 DOM 的 st-meta 元素提取到期日期 (不依赖页面语言)
def get_expiry_from_dom(sb) -> str:
    for selector in ['span.st-meta', '.st-meta', '[class*="st-meta"]']:
        try:
            if sb.is_element_present(selector):
                match = re.search(DATE_RE, sb.get_text(selector))
                if match:
                    return normalize_date(match.group(1))
        except Exception:
            pass
    return None

SCRIPT_VERSION = "2026-12-28-cookie-cache-v2"


# 主流程
def main():
    global LOGIN_METHOD
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print(f"   version: {SCRIPT_VERSION}")
    print("#" * 25)

    IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
    PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip() or "http://127.0.0.1:1080"
    HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true" 

    sb_kwargs = {"uc": True, "headless": HEADLESS, "locale_code": "en-US"}
    chrome_args = []

    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
        sb_kwargs["proxy"] = PROXY_SERVER
        # 代理场景下禁止 WebRTC 走直连 UDP, 避免真实 IP 泄露与出口 IP 不一致
        chrome_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    else:
        print("🍭 未使用代理，直连访问")

    if os.name != "nt":
        # Linux/Xvfb 无 GPU: 默认 WebGL 为 none, 是 Turnstile 判定机器人的强信号。
        # 用 SwiftShader 软件渲染提供 WebGL (Chrome 132+ 还需 --enable-unsafe-swiftshader)。
        sb_kwargs["swiftshader"] = True
        chrome_args.append("--enable-unsafe-swiftshader")

    if chrome_args:
        sb_kwargs["chromium_arg"] = chrome_args

    with SB(**sb_kwargs) as sb:
        try:
            ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
            print(f"📍 当前出口IP: {ip}")
        except Exception as e:
            print(f"⚠️ 获取出口 IP 失败: {e}")

        login_ok = False
        login_method = ""

        # ---------- 1) 优先缓存 Cookie 登录 (跳过登录页与第 1 道 Turnstile) ----------
        cached_cookies = load_cookie_cache(COOKIE_FILE, COOKIE_HOST)
        if cached_cookies:
            print(f"🍪 发现 Cookie 缓存 ({len(cached_cookies)} 条), 尝试直接登录...")
            try:
                sb.open(f"{BASE_URL}/robots.txt")
                sb.wait_for_ready_state_complete()
                added = apply_cookies_to_browser(sb, cached_cookies)
                print(f"🍪 已写入 {added} 条 Cookie, 前往账单页...")
                if added > 0:
                    sb.open(f"{BASE_URL}/dash/billings")
                    sb.wait_for_ready_state_complete()
                    apply_timezone(sb)
                    sb.sleep(3)
                    current_url = sb.get_current_url()
                    print(f"📝 当前URL: {current_url}")
                    if is_logged_in_billings(sb, current_url):
                        login_ok = True
                        login_method = "缓存 Cookie 登录"
                        print("✅ 缓存 Cookie 登录成功, 已跳过登录页和 Turnstile")
                    else:
                        print("ℹ️ Cookie 缓存已失效 (未到达账单页), 回退账号密码登录")
            except Exception as e:
                print(f"⚠️ Cookie 缓存登录异常: {type(e).__name__}")
        else:
            print("ℹ️ 未发现可用的 Cookie 缓存, 使用账号密码登录")

        # ---------- 2) 回退: 账号密码登录 (整段兜异常, 失败只标记 login_ok=False 走统一失败通知) ----------
        if not login_ok and EMAIL and PASSWORD:
            login_method = "账号密码登录"
            print("🚀 启动浏览器...")
            try:
                clear_browser_cookies(sb)
                print(f"🌐 访问 {BASE_URL}/login")
                sb.open(f"{BASE_URL}/login")
                sb.wait_for_ready_state_complete()
                apply_timezone(sb)
                sb.sleep(5)
                sb.click('button[type="submit"]') # 点击 Continue with email 按钮
                sb.sleep(15)  # 等待页面加载
                print(f"📧 填写邮箱...")
                sb.input('input[type="email"]', EMAIL)
                sb.sleep(3)
                print(f"🔑 填写密码...")
                sb.input('input[type="password"]', PASSWORD)
                sb.sleep(6)

                if wait_turnstile_present(sb):
                    if not handle_turnstile(sb):
                        print("❌ 登录界面的 Turnstile 验证失败, 打印现场诊断:")
                        try:
                            diag_turnstile_dom(sb)
                        except Exception:
                            pass
                        try:
                            sb.save_screenshot("turnstile_failed.png")
                            print("📸 已保存失败截图: turnstile_failed.png")
                        except Exception:
                            pass
                else:
                    print("ℹ️ 未检测到 Turnstile")
                sb.sleep(1)
                sb.click('button[type="submit"]') # 点击登录按钮
                print("🖱️ 提交登录按钮")
                sb.sleep(6)  # 等待页面加载
                sb.wait_for_ready_state_complete()
                sb.open(f"{BASE_URL}/dash/billings")
                sb.wait_for_ready_state_complete()
                apply_timezone(sb)
                sb.sleep(3)
                current_url = sb.get_current_url()
                current_title = sb.get_title()
                print(f"📝 当前URL: {current_url}, Title: {current_title}")

                if is_logged_in_billings(sb, current_url):
                    login_ok = True
                    print("✅ 账号密码登录成功,当前已到达账单页")
                else:
                    print(f"❌ 账号密码登录后仍未到达账单页，当前URL: {current_url}")
            except Exception as e:
                    print(f"❌ 账号密码登录过程异常: {type(e).__name__}: {str(e)[:150]}")

        if not login_ok:
            send_telegram_message(format_notification("❌ 登录失败", error="Cookie 缓存与账号密码登录均失败", login_method=login_method or "—"))
            return

        LOGIN_METHOD = login_method
        # 登录成功立即保存最新 Cookie: 后面就算冷却 / 续期失败, 下次也能直接复用
        save_cookie_cache_safe(sb)

        # 刚进入账单页: 清掉可能挡住续期弹窗的隐私同意浮窗与底部广告条
        dismiss_blocking_overlays(sb, tag="账单页")

        # 提取当前到期日期
        sb.sleep(3)
        try:
            page_source = sb.get_page_text() + "\n" + sb.get_page_source()
        except Exception:
            page_source = sb.get_page_source()
        current_expiry = get_expiry_from_dom(sb) or extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_selector = None
        countdown_text = None
        possible_selectors = [
            'type:button("Renew free plan")',
            'button:contains("Renew free plan")',
            '[class*="btn btn-primary btn-sm"]',
        ]

        for selector in possible_selectors:
            try:
                if sb.is_element_visible(selector):
                    button_text = sb.get_text(selector)
                    # "Renew in HH:MM:SS" / "Renewal cooldown HH:MM:SS" 都表示冷却中, 时间为距可续期的剩余时长
                    match = re.search(r"(?:Renew in|Renewal cooldown)\s+(\d{1,2}:\d{2}:\d{2})", button_text, re.I)
                    if match:
                        countdown_text = match.group(1)
                        print(f"⏳ 续期冷却中, 未到续期时间: '{button_text}'")
                        break
                    elif "Renew" in button_text:
                        outer_renew_selector = selector
                        print(f"✅ 续期按钮可用: '{button_text}'")
                        break
            except Exception as e:
                pass

        # 点击外部续期按钮等待弹窗
        if outer_renew_selector:
            print("🔄 点击外部续期按钮，等待验证窗口...")
            try:
                sb.sleep(2)
                sb.click(outer_renew_selector)
                sb.sleep(6)
            except Exception as e:
                print(f"❌ 点击外部按钮失败: {e}")
                send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
                return

            # 点击后偶尔盖着 Google 广告弹窗: 检测到就点它的 Close 关闭, 没有就跳过
            ensure_no_ad(sb, outer_renew_selector)
            dismiss_blocking_overlays(sb, tag="续期弹窗打开后")

            # 有时会先弹出 "Ads keep the free plan free" 提示框, 需先点
            # "Continue with the free plan" 才能进入续期弹窗 (有时不弹, 直接进弹窗)
            continue_selectors = [
                'button:contains("Continue with the free plan")',
                'div[role="dialog"] button.btn-ghost:contains("Continue with the free plan")',
                'xpath://button[contains(normalize-space(.), "Continue with the free plan")]',
            ]
            for _ in range(15):
                clicked = False
                for sel in continue_selectors:
                    try:
                        if sb.is_element_visible(sel):
                            sb.click(sel)
                            clicked = True
                            print("🖱️ 已点击 'Continue with the free plan' 按钮, 等待续期弹窗...")
                            sb.sleep(6)
                            break
                    except Exception:
                        pass
                if clicked:
                    break
                if js(sb, TURNSTILE_EXISTS_JS, False):
                    break
                sb.sleep(1)

            # 点 "Continue with the free plan" 后也可能再弹广告, 处理 Turnstile 前再确认一次
            ensure_no_ad(sb)
            dismiss_blocking_overlays(sb, tag="Turnstile前")

            # 处理弹窗中的 Turnstile —— 与登录界面同一套 solve_turnstile 逻辑
            turnstile_passed = True  # 未检测到 Turnstile 时视为无需验证
            if wait_turnstile_present(sb, timeout=30):
                turnstile_passed = handle_turnstile(sb, timeout=120)
            else:
                print("ℹ️ 弹窗内未检测到 Turnstile (30s), 可能无需验证")

            if not turnstile_passed:
                print("❌ Turnstile 验证最终未通过, 打印现场诊断:")
                try:
                    diag_turnstile_dom(sb)
                except Exception:
                    pass
                try:
                    sb.save_screenshot("turnstile_failed.png")
                    print("📸 已保存失败截图: turnstile_failed.png")
                except Exception:
                    pass
                print("❌ Turnstile 验证最终未通过，脚本退出")
                send_telegram_message(format_notification("❌ 续期失败", error="Turnstile 验证未通过"))
                return

            # 点击续期按钮
            print("⏳ 等待续期按钮可用并点击...")
            time.sleep(5) 

            # 提交前再清一次遮挡 (底部广告条常盖住 "Renew for X days" 按钮下半部)
            dismiss_blocking_overlays(sb, tag="续期提交前")

            modal_button_clicked = False
            selector = 'div[role="dialog"] button.btn-primary' 
            # 优先用 JS 直接触发弹窗主按钮的 click: 即使底部广告/折叠柄残留,
            # 坐标点击会点到广告的折叠柄而不是按钮, JS 点击不受影响
            try:
                js_click = js(sb, """
                    var btns = document.querySelectorAll('div[role=\"dialog\"] button.btn-primary');
                    for (var i = 0; i < btns.length; i++) {
                        var b = btns[i];
                        var r = b.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        if (b.disabled || b.getAttribute('aria-disabled') === 'true') return 'disabled';
                        b.click();
                        return 'clicked';
                    }
                    return 'not_found';
                """, "", None)
                print(f"🖱️ JS 触发续期按钮结果: {js_click}")
                if js_click == "clicked":
                    modal_button_clicked = True
                    print("✅ 已点击续期按钮 (JS 直接触发)")
                elif js_click == "disabled":
                    print("⏳ 续期按钮仍是禁用状态, 尝试 WebDriver 点击...")
            except Exception as e:
                print(f"⚠️ JS 触发续期按钮异常: {e}")
            if not modal_button_clicked:
                try:
                    sb.click(selector, timeout=8)
                    modal_button_clicked = True
                    print("✅ 已点击续期按钮")
                except Exception as e:
                    print(f"续期按钮点击失败: {e}")

            sb.sleep(5)
            sb.refresh()
            print("⏳ 等待新的过期时间...")
            sb.wait_for_ready_state_complete()
            sb.sleep(3)
            # 续期检查后也把最新 Cookie 写回缓存, 保持会话新鲜
            save_cookie_cache_safe(sb)

            # 提取新的到期日期和倒计时
            try:
                new_page_text = sb.get_page_text() + "\n" + sb.get_page_source()
            except Exception:
                new_page_text = sb.get_page_source()
            new_expiry = get_expiry_from_dom(sb) or extract_expiry_date(new_page_text)
            new_match = re.search(r"(?:Renewal cooldown|Renew in)\s+(\d{1,2}:\d{2}:\d{2})", new_page_text)
            if new_match:
                new_countdown = new_match.group(1)
                print(f"✅ 续期成功！新的倒计时: {new_countdown}")
                if new_expiry:
                    print(f"📅 新的到期日期: {new_expiry}")
                send_telegram_message(
                    format_notification(
                        "✅ 续期成功",
                        cooldown=f"{format_countdown(new_countdown)}后",
                        expiry_date=new_expiry or "（未获取到）"
                    )
                )
            else:
                if new_expiry and new_expiry != current_expiry:
                    print(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
                    send_telegram_message(
                        format_notification(
                            "✅ 续期成功",
                            extra="到期日期已更新",
                            expiry_date=new_expiry
                        )
                    )
                else:
                    print("⚠️ 续期结果未知，到期日期未变化，请手动检查")
                    send_telegram_message(
                        format_notification(
                            "⚠️ 续期可能未成功",
                            extra="请登录后台检查",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )

        else:
            if countdown_text:
                friendly = format_countdown(countdown_text)
                print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                send_telegram_message(
                    format_notification(
                        "⏳ 未到续期时间",
                        cooldown=f"{friendly}后",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                send_telegram_message(
                    format_notification(
                        "ℹ️ 无需续期",
                        extra="当前状态未知，请手动检查",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )

        save_cookie_cache_safe(sb)
        print("🏁 脚本执行完毕")

if __name__ == "__main__":
    main()
