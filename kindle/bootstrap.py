#!/mnt/us/python3/bin/python3.9
# -*- coding: utf-8 -*-
"""f1dash 启动引导(bootstrap)。设备上以 f1dash.py 名运行,是守护进程的入口;
真正的守护逻辑在同目录的 f1dash-payload.py 里。

为什么需要它(2026-11-30):
Kindle 到 Oracle 的链路有效速度只有约 2-3KB/s 且会多秒卡顿,旧版
f1dash.py 的自更新是一次性整包读(180s 超时、无重试),160KB 文件
11-29 四次更新全失败(0 字节、没到服务器、发完仍失败、61% 截断)。
分块断点续传的新代码写好了,却卡在同一个坏通道装不上去——先有鸡
还是先有蛋。这个引导只有约 3KB,走老路一次就能装上;装上后由它
分块取真正的代码,以后更新再也不怕链路卡住。

启动流程:
1. 取 payload 清单(f1dash-payload.version.json,Ed25519 签名),本地
   payload sha 一致就直接跑;不一致则分块下载(32KB/块,Range 头,
   每块 60s 超时、失败重试两次),验签→验 sha→py_compile→import
   烟测→原子替换,再跑。
2. payload 以 in-process exec 跑(__name__=="__main__",
   __file__ 指到 payload):本进程的 cmdline 永远是
   "python3 .../f1dash.py alwayson",KUAL 脚本的 pidfile 检查、
   pkill -f "f1dash[.]py alwayson"、kindle/deploy.sh 全都不用改。
3. payload 不存在且下载失败时,退回 f1dash.py.bak(旧版单文件代码)
   继续跑屏;旧代码下次 update_code 会重新拉引导(3KB,稳),再由
   引导取 payload,自愈。什么都没有才退出(返回 1)。
4. payload 自己的自更新(见 payload 的 _check_self_update)负责以后
   的 payload 更新和引导更新;引导本身只在启动时把关。

安全:payload 清单的签名门与旧版同一条——签名是对文件字节的
Ed25519 签名,私钥只在 Muse 的 VM 上;验签失败一律拒绝,旧代码
继续跑。引导自身的发布件也一样签名(见 cloud/sign_release.py)。
"""

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

BOOTSTRAP_PATH = os.path.abspath(__file__)
PAYLOAD_PATH = os.path.join(os.path.dirname(BOOTSTRAP_PATH),
                           "f1dash-payload.py")
PAYLOAD_MANIFEST_URL = "http://149.118.42.190:8080/f1/f1dash-payload.version.json"
PAYLOAD_URL = "http://149.118.42.190:8080/f1/f1dash-payload.py"
SERVICE_LOG = "/mnt/us/f1dash/service.log"

# 与 payload 的 SIGNING_PUBLIC_KEY_HEX 相同(签名私钥只在 Muse 的 VM 上)。
# cloud/sign_release.py 发布引导时也会从本文件读这个公钥核对,改了它
# 就签不出来——换钥匙只能手动重装(见 sign_release.py 的 Lost-key 警告)。
SIGNING_PUBLIC_KEY_HEX = "f8d5f3ddbd402230710272f40380cf12c0a06519dabb4882e1347ebf539f0928"

CODE_DOWNLOAD_TIMEOUT = 300
CODE_CHUNK_BYTES = 32768
CODE_CHUNK_TIMEOUT = 60

# SS_SIZE 只为旧版代码的 import 烟测存在:设备上旧版 _check_self_update
# 的烟测是 import f1dash; print('import ok', f1dash.SS_SIZE),引导没有
# 这个名字会在 2026-11-30 fix-06 那样以 import smoke test failed 被拒。
# 引导本身不用它画图(画图是 payload 的事),值与 payload 的一致即可。
SS_SIZE = (758, 1024)

# --- 以下 log/_ed25519_verify/_sha256_file/_http_json/_parse_content_range_total/
#     _fetch_range/_download_whole/_download_code 与 payload 的同名函数逐字
#     相同(由脚本从 kindle/f1dash.py 抽取拼装,见仓库说明);改一处要两处一起改。

_ED_Q = 2 ** 255 - 19
_ED_L = 2 ** 252 + 27742317777372353535851937790883648493

def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(SERVICE_LOG, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _ed25519_verify(pubkey, message, sig):
    """Ed25519 验签(纯 hashlib,无第三方库):签名有效 True,否则 False,永不抛异常。

    签名是对文件字节本身的 Ed25519 签名,与清单/URL 无关——攻击者就算换
    了清单里的 url、sha,也伪造不了签名。"""
    try:
        if len(sig) != 64 or len(pubkey) != 32:
            return False
        q = _ED_Q
        d = -121665 * pow(121666, q - 2, q) % q
        I = pow(2, (q - 1) // 4, q)

        def inv(x):
            return pow(x, q - 2, q)

        def xrecover(y):
            xx = (y * y - 1) * inv(d * y * y + 1)
            x = pow(xx, (q + 3) // 8, q)
            if (x * x - xx) % q != 0:
                x = (x * I) % q
            if x % 2 != 0:
                x = q - x
            return x

        def edwards(P, Qpt):
            x1, y1 = P
            x2, y2 = Qpt
            x3 = (x1 * y2 + x2 * y1) * inv(1 + d * x1 * x2 * y1 * y2)
            # 曲线是 a=-1 的 twisted Edwards,y3 分子是 y1*y2 + x1*x2
            # (a=+1 的公式是减号,写错会把所有点算出曲线外)。
            y3 = (y1 * y2 + x1 * x2) * inv(1 - d * x1 * x2 * y1 * y2)
            return [x3 % q, y3 % q]

        def scalarmult(P, e):
            if e == 0:
                return [0, 1]
            Qpt = scalarmult(P, e // 2)
            Qpt = edwards(Qpt, Qpt)
            if e & 1:
                Qpt = edwards(Qpt, P)
            return Qpt

        def bit(h, i):
            return (h[i // 8] >> (i % 8)) & 1

        def decodepoint(s):
            y = sum(2 ** i * bit(s, i) for i in range(0, 255))
            x = xrecover(y)
            if x & 1 != bit(s, 255):
                x = q - x
            if (-x * x + y * y - 1 - d * x * x * y * y) % q != 0:
                raise ValueError("point not on curve")
            return [x, y]

        def Hint(m):
            return int.from_bytes(hashlib.sha512(m).digest(), "little")

        By = 4 * inv(5)
        Bx = xrecover(By)
        B = [Bx % q, By % q]
        R = decodepoint(sig[:32])
        A = decodepoint(pubkey)
        S = int.from_bytes(sig[32:], "little")
        if S >= _ED_L:
            return False
        h = Hint(sig[:32] + pubkey + message)
        return scalarmult(B, S) == edwards(R, scalarmult(A, h))
    except Exception:
        return False


def _sha256_file(path):
    """文件 SHA-256 hex;缺失/异常返回 None。"""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def _http_json(url, payload=None, timeout=15):
    """GET(无 payload)或 POST JSON;返回解析后的 dict,失败返回 None(不抛异常)。"""
    try:
        data = None
        headers = {"User-Agent": "f1dash-telemetry/1.0", "Accept": "*/*"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except Exception as exc:
        log("http json %s failed: %r" % (url, repr(exc)[:80]))
        return None


def _parse_content_range_total(crange):
    """从 Content-Range 头取总长,如 "bytes 0-32767/157179" -> 157179。
    解析不出返回 None。"""
    try:
        return int(str(crange).rsplit("/", 1)[1])
    except Exception:
        return None


def _fetch_range(url, start, end):
    """取一个 Range 块(bytes=start-end),60s 超时、失败重试两次(新建连接,
    间隔 2s)。成功返回恰好 end-start+1 字节,失败返回 None。"""
    want = end - start + 1
    for attempt in (1, 2, 3):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "f1dash-telemetry/1.0",
                "Range": "bytes=%d-%d" % (start, end)})
            with urllib.request.urlopen(req, timeout=CODE_CHUNK_TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                if status != 206:
                    log("self-update: chunk %d status %s" % (start, status))
                else:
                    body = resp.read(want + 1)
                    if len(body) == want:
                        return body
                    log("self-update: chunk %d short (%d/%d bytes)"
                        % (start, len(body), want))
        except Exception as exc:
            log("self-update: chunk %d attempt %d failed: %r"
                % (start, attempt, exc))
        if attempt < 3:
            time.sleep(2)
    return None


def _download_whole(url):
    """整包下载(老行为):300s 超时、失败重试两次。只在服务器不支持
    Range(首块回 200)时用;nginx 静态文件原生支持 Range,正常走分块。"""
    for attempt in (1, 2, 3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "f1dash-telemetry/1.0"})
            with urllib.request.urlopen(req, timeout=CODE_DOWNLOAD_TIMEOUT) as resp:
                return resp.read(2 * 1024 * 1024 + 1)
        except Exception as exc:
            log("self-update: download attempt %d failed: %r" % (attempt, exc))
            if attempt < 3:
                time.sleep(2)
    return None


def _download_code(url):
    """分块断点续传下载代码文件:每 32KB 一块、各带 Range 头单独请求。
    2026-11-29 的教训:单次整包下载在 Kindle 链路上是赌博——15:30 那轮
    210KB 传 3 分半后 180s 无数据超时;17:00 那轮甚至连请求都没到服务
    器。切成 5 块后,卡住只丢当前块,每块独立重试两次;总长自首块的
    Content-Range 取,收完核对总字节数(sha 门在调用方另验)。
    服务器不支持 Range(首块回 200)时退回整包读。成功返回完整字节串,
    失败返回 None。"""
    parts = None
    total = None
    start = 0
    for attempt in (1, 2, 3):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "f1dash-telemetry/1.0",
                "Range": "bytes=0-%d" % (CODE_CHUNK_BYTES - 1)})
            with urllib.request.urlopen(req, timeout=CODE_CHUNK_TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                if status == 206:
                    crange = ""
                    try:
                        crange = resp.getheader("Content-Range") or ""
                    except Exception:
                        pass
                    total = _parse_content_range_total(crange)
                    if total is None or total > 2 * 1024 * 1024:
                        log("self-update: bad Content-Range %r, abort" % (crange,))
                        return None
                    first = resp.read(CODE_CHUNK_BYTES + 1)
                    if len(first) > CODE_CHUNK_BYTES:
                        log("self-update: first chunk oversize, abort")
                        return None
                    parts = [first]
                    start = len(first)
                    break
                if status == 200:
                    return _download_whole(url)
                log("self-update: first chunk status %s, abort" % (status,))
                return None
        except Exception as exc:
            log("self-update: first chunk attempt %d failed: %r" % (attempt, exc))
            if attempt == 3:
                return None
            time.sleep(2)
    if parts is None:
        return None
    while start < total:
        end = min(start + CODE_CHUNK_BYTES - 1, total - 1)
        chunk = _fetch_range(url, start, end)
        if chunk is None:
            log("self-update: chunk %d failed after 3 attempts" % start)
            return None
        parts.append(chunk)
        start += len(chunk)
    blob = b"".join(parts)
    if len(blob) != total:
        log("self-update: incomplete download (%d/%d bytes)" % (len(blob), total))
        return None
    return blob

def _verify_blob(blob, manifest):
    """验签(Ed25519,第一道门)+验 sha;都过 True,否则记日志 False。"""
    sig_b64 = manifest.get("signature")
    if not sig_b64:
        log("bootstrap: manifest has no signature, abort")
        return False
    try:
        sig = base64.b64decode(sig_b64, validate=True)
    except Exception:
        log("bootstrap: signature is not valid base64, abort")
        return False
    try:
        pubkey = bytes.fromhex(SIGNING_PUBLIC_KEY_HEX)
    except Exception:
        pubkey = b""
    if not _ed25519_verify(pubkey, blob, sig):
        log("bootstrap: bad signature, abort")
        return False
    if hashlib.sha256(blob).hexdigest() != manifest.get("sha256"):
        log("bootstrap: sha256 mismatch, abort")
        return False
    return True


def _install_payload(blob, manifest, want_sha):
    """py_compile + import 烟测 + 原子替换 payload;成功 True,失败 False。

    烟测把文件拷到隔离目录以 f1dash_payload 名导入(顶层只定义常量/
    导入,不联网不碰硬件),并检查 SS_SIZE 存在——与 payload 自更新
    的烟测同一条标准,只是模块名不能带连字符。
    """
    new_path = PAYLOAD_PATH + ".new"
    try:
        with open(new_path, "wb") as f:
            f.write(blob)
        r = subprocess.run([sys.executable, "-m", "py_compile", new_path],
                           capture_output=True, timeout=60)
        if r.returncode != 0:
            log("bootstrap: payload py_compile failed: %r" % (r.stderr[:100],))
            os.remove(new_path)
            return False
        test_dir = "/tmp/_boot_test"
        try:
            os.makedirs(test_dir, exist_ok=True)
            shutil.copyfile(new_path,
                            os.path.join(test_dir, "f1dash_payload.py"))
            r = subprocess.run(
                [sys.executable, "-c",
                 "import sys; sys.path.insert(0, '/tmp/_boot_test');"
                 "import f1dash_payload; print('import ok', f1dash_payload.SS_SIZE)"],
                capture_output=True, timeout=60, cwd=test_dir)
            if r.returncode != 0:
                log("bootstrap: payload import smoke test failed: %r"
                    % (r.stderr[:100],))
                os.remove(new_path)
                return False
        finally:
            shutil.rmtree(test_dir, ignore_errors=True)
    except Exception as exc:
        log("bootstrap: payload verify failed: %r" % exc)
        try:
            os.remove(new_path)
        except Exception:
            pass
        return False
    bak = PAYLOAD_PATH + ".bak"
    try:
        if os.path.exists(PAYLOAD_PATH):
            os.replace(PAYLOAD_PATH, bak)
        try:
            os.replace(new_path, PAYLOAD_PATH)
        except Exception:
            if os.path.exists(bak):
                os.replace(bak, PAYLOAD_PATH)
            raise
        with open(PAYLOAD_PATH + ".update.json", "w") as f:
            json.dump({"to": want_sha,
                       "version": manifest.get("version"),
                       "at": time.strftime("%Y-%m-%d %H:%M:%S",
                                           time.gmtime(time.time() + 8 * 3600))}, f)
    except Exception as exc:
        log("bootstrap: payload replace failed: %r" % exc)
        return False
    log("bootstrap: payload installed (%s)" % want_sha[:8])
    return True


def _ensure_payload():
    """保证 payload 可跑:返回能跑的文件路径,拿不到返回 None。

    清单一致直接跑;不一致分块下载,失败时有旧 payload 就跑旧的(屏不死),
    没有旧的才返回 None(调用方再退回 .bak)。清单拉不到也一样 fail-open。
    """
    manifest = _http_json(PAYLOAD_MANIFEST_URL, timeout=15)
    if not isinstance(manifest, dict):
        log("bootstrap: payload manifest fetch failed")
        return PAYLOAD_PATH if os.path.exists(PAYLOAD_PATH) else None
    want_sha = manifest.get("sha256")
    if not want_sha:
        log("bootstrap: manifest has no sha256")
        return PAYLOAD_PATH if os.path.exists(PAYLOAD_PATH) else None
    cur = _sha256_file(PAYLOAD_PATH)
    if cur == want_sha:
        return PAYLOAD_PATH
    url = manifest.get("url") or PAYLOAD_URL
    log("bootstrap: payload %s -> %s" % ((cur or "")[:8], want_sha[:8]))
    blob = _download_code(url)
    if blob is None or len(blob) > 2 * 1024 * 1024:
        log("bootstrap: payload download failed")
        return PAYLOAD_PATH if os.path.exists(PAYLOAD_PATH) else None
    if not _verify_blob(blob, manifest):
        return PAYLOAD_PATH if os.path.exists(PAYLOAD_PATH) else None
    if _install_payload(blob, manifest, want_sha):
        return PAYLOAD_PATH
    return PAYLOAD_PATH if os.path.exists(PAYLOAD_PATH) else None


def _run_file(path):
    """in-process 执行目标文件(__name__=="__main__",__file__ 指到它)。

    不用 os.execv:本进程的 cmdline 永远是 "python3 .../f1dash.py
    alwayson",KUAL 脚本的 pidfile 检查、pkill、deploy.sh 全都不用改。
    目标文件的 sys.exit(main()) 会以 SystemExit 穿出 exec,进程按
    那个码退出——这里不吞它。
    """
    with open(path, "rb") as f:
        code = f.read()
    g = {"__name__": "__main__", "__file__": path, "__package__": None}
    exec(compile(code, path, "exec"), g)


def main():
    argv = sys.argv[1:]
    mode = next((a for a in argv if not a.startswith("--")), "png")
    target = None
    if mode in ("alwayson", "service"):
        # 守护模式:启动时把关,拿不到就重试两次(每轮 _download_code
        # 内部每块已重试两次,这里只补整段重来)。
        for attempt in (1, 2, 3):
            target = _ensure_payload()
            if target:
                break
            log("bootstrap: ensure attempt %d failed, retrying" % attempt)
            if attempt < 3:
                time.sleep(5)
    elif os.path.exists(PAYLOAD_PATH):
        target = PAYLOAD_PATH
    else:
        target = _ensure_payload()
    if target:
        _run_file(target)
        return 0
    bak = BOOTSTRAP_PATH + ".bak"
    if os.path.exists(bak):
        # 旧版单文件代码:屏继续跑;它下次 update_code 会重新拉引导
        # (3KB,稳),再由引导取 payload,自愈。调试模式下自动自更新被
        # wifi_hold 挡住,要再发一次 update_code 才走这条路。
        log("bootstrap: no payload, falling back to .bak (old single-file code)")
        _run_file(bak)
        return 0
    log("bootstrap: no runnable payload and no .bak, exiting")
    return 1


if __name__ == "__main__":
    sys.exit(main())
