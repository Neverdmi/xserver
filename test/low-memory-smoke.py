#!/usr/bin/env python3
"""Run real X11 clients on an isolated local X server and record server PSS.

No display or session belonging to the user is used. The server starts with
a private authorization cookie and no TCP listener. The workload uses normal
Xlib requests, including a valid large pixmap and window property transfer.
"""
import argparse
import ctypes as C
import json
import os
from pathlib import Path
import secrets
import statistics
import subprocess
import tempfile
import time

U, I, P, UL = C.c_uint, C.c_int, C.c_void_p, C.c_ulong
x = C.CDLL("libX11.so.6")


def bind(name, args, result=I):
    f = getattr(x, name)
    f.argtypes = args
    f.restype = result
    return f


open_display = bind("XOpenDisplay", [C.c_char_p], P)
close_display = bind("XCloseDisplay", [P])
sync = bind("XSync", [P, I])
root = bind("XDefaultRootWindow", [P], UL)
create_window = bind("XCreateSimpleWindow", [P, UL, I, I, U, U, U, UL, UL], UL)
map_window = bind("XMapWindow", [P, UL])
create_pixmap = bind("XCreatePixmap", [P, UL, U, U, U], UL)
free_pixmap = bind("XFreePixmap", [P, UL])
create_gc = bind("XCreateGC", [P, UL, UL, P], P)
free_gc = bind("XFreeGC", [P, P])
foreground = bind("XSetForeground", [P, P, UL])
fill = bind("XFillRectangle", [P, UL, P, I, I, U, U])
get_image = bind("XGetImage", [P, UL, I, I, U, U, UL, I], P)
put_image = bind("XPutImage", [P, UL, P, P, I, I, I, I, U, U])
get_pixel = bind("XGetPixel", [P, I, I], UL)
destroy_image = bind("XDestroyImage", [P])
intern = bind("XInternAtom", [P, C.c_char_p, I], UL)
change_property = bind("XChangeProperty", [P, UL, UL, UL, I, I, P, I])
delete_property = bind("XDeleteProperty", [P, UL, UL])
get_property = bind("XGetWindowProperty", [
    P, UL, UL, C.c_long, C.c_long, I, UL, C.POINTER(UL),
    C.POINTER(I), C.POINTER(UL), C.POINTER(UL), C.POINTER(P)
])
xfree = bind("XFree", [P])
query_extension = bind("XQueryExtension", [P, C.c_char_p, C.POINTER(I),
                                            C.POINTER(I), C.POINTER(I)])
extended_size = bind("XExtendedMaxRequestSize", [P], C.c_long)


def mem_kib(pid):
    proc = Path("/proc") / str(pid)
    for file in ("smaps_rollup", "smaps"):
        try:
            vals = [int(line.split()[1]) for line in
                    (proc / file).read_text().splitlines() if line.startswith("Pss:")]
        except OSError:
            continue
        if vals:
            return sum(vals)
    raise RuntimeError("PSS unavailable for test server")


def snapshot(pid):
    time.sleep(.15)
    return int(statistics.median(mem_kib(pid) for _ in range(3)))


def display_number():
    for _ in range(100):
        n = 100 + secrets.randbelow(1900)
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise RuntimeError("no unused test display found")


def check_extension(d, name):
    a, b, c = I(), I(), I()
    return bool(query_extension(d, name.encode(), C.byref(a), C.byref(b), C.byref(c)))


def regular_workload(d, w, do_large):
    size = 320 if do_large else 48
    pm = create_pixmap(d, w, size, size, 24)
    gc = create_gc(d, pm, 0, None)
    assert pm and gc
    try:
        foreground(d, gc, 0x123456)
        fill(d, pm, gc, 0, 0, size, size)
        im = get_image(d, pm, 0, 0, size, size, UL(-1).value, 2)
        assert im
        try:
            assert get_pixel(im, size // 2, size // 2) == 0x123456
            # Valid large image upload and download, with pixel round trip.
            put_image(d, pm, gc, im, 0, 0, 0, 0, size, size)
        finally:
            destroy_image(im)
        im = get_image(d, pm, 0, 0, size, size, UL(-1).value, 2)
        assert im
        try:
            assert get_pixel(im, 0, 0) == 0x123456
        finally:
            destroy_image(im)
    finally:
        free_gc(d, gc)
        free_pixmap(d, pm)

    atom = intern(d, b"_LOW_MEMORY_TEST_DATA", 0)
    n = 524288 if do_large else 3072
    payload = bytes((i % 251 for i in range(n)))
    buf = C.create_string_buffer(payload)
    if do_large:
        assert extended_size(d) * 4 >= n + 32, "BIG-REQUESTS not enabled"
    change_property(d, w, atom, 31, 8, 0, buf, n)  # XA_STRING
    actual_type, items, after, fmt, out = UL(), UL(), UL(), I(), P()
    rc = get_property(d, w, atom, 0, (n + 3) // 4, 0, 31,
                      C.byref(actual_type), C.byref(fmt), C.byref(items),
                      C.byref(after), C.byref(out))
    assert rc == 0 and items.value == n and after.value == 0 and fmt.value == 8
    try:
        assert C.string_at(out, n) == payload, "property round-trip mismatch"
    finally:
        xfree(out)
    delete_property(d, w, atom)
    sync(d, 0)



def render_glyph_workload(d, w):
    """Exercise standard A8/ARGB glyph caches, eviction and a large glyph."""
    xr = C.CDLL("libXrender.so.1")

    def rb(name, args, result=None):
        f = getattr(xr, name)
        f.argtypes, f.restype = args, result
        return f

    class GlyphInfo(C.Structure):
        _fields_ = [(k, C.c_ushort) for k in ("width", "height")] + [
            (k, C.c_short) for k in ("x", "y", "xOff", "yOff")]

    class Color(C.Structure):
        _fields_ = [(k, C.c_ushort) for k in ("red", "green", "blue", "alpha")]

    find = rb("XRenderFindStandardFormat", [P, I], P)
    picture = rb("XRenderCreatePicture", [P, UL, P, UL, P], UL)
    solid = rb("XRenderCreateSolidFill", [P, C.POINTER(Color)], UL)
    freepic = rb("XRenderFreePicture", [P, UL])
    glyphset = rb("XRenderCreateGlyphSet", [P, P], UL)
    freeglyph = rb("XRenderFreeGlyphSet", [P, UL])
    addglyph = rb("XRenderAddGlyphs", [P, UL, C.POINTER(UL), C.POINTER(GlyphInfo), I, P, I])
    composite = rb("XRenderCompositeString16", [P, I, UL, UL, P, UL, I, I, I, I,
                                               C.POINTER(C.c_ushort), I])
    pm = create_pixmap(d, w, 128, 128, 24)
    gc = create_gc(d, pm, 0, None)
    rgb = find(d, 1)  # PictStandardRGB24
    src = solid(d, C.byref(Color(65535, 0, 0, 65535)))
    dst = picture(d, pm, rgb, 0, None)
    assert src and dst and gc and rgb
    try:
        for standard, cpp in ((2, 1), (0, 4)):
            gf = find(d, standard)
            gs = glyphset(d, gf)
            assert gf and gs
            try:
                # Distinct masks defeat deduplication. 300 32x32 glyphs
                # exceed a 512x512 atlas; the 96x96 glyph exercises fallback.
                for start in range(1, 301, 30):
                    n = min(30, 301 - start)
                    gids = (UL * n)(*range(start, start + n))
                    infos = (GlyphInfo * n)(*[GlyphInfo(32, 32, 0, 0, 32, 0)] * n)
                    data = bytearray()
                    for ident in gids:
                        payload = bytearray([255]) * (32 * 32 * cpp)
                        payload[0:2] = ident.to_bytes(2, "little")
                        data += payload
                    buf = C.create_string_buffer(bytes(data))
                    addglyph(d, gs, gids, infos, n, buf, len(data))
                large = (UL * 1)(301)
                info = (GlyphInfo * 1)(GlyphInfo(96, 96, 0, 0, 96, 0))
                data = C.create_string_buffer(bytes([255]) * (96 * 96 * cpp))
                addglyph(d, gs, large, info, 1, data, 96 * 96 * cpp)
                for n in range(1, 302):
                    foreground(d, gc, 0)
                    fill(d, pm, gc, 0, 0, 128, 128)
                    char = (C.c_ushort * 1)(n)
                    composite(d, 3, src, dst, None, gs, 0, 0, 0, 0, char, 1)
                    if n in (1, 257, 300, 301):
                        im = get_image(d, pm, 0, 0, 128, 128, UL(-1).value, 2)
                        assert im
                        try:
                            assert get_pixel(im, 16, 16) == 0xff0000, (standard, n)
                        finally:
                            destroy_image(im)
            finally:
                freeglyph(d, gs)
        sync(d, 0)
        print("RENDER_GLYPH_PASS 301 distinct A8 and ARGB glyphs", flush=True)
    finally:
        freepic(d, dst)
        freepic(d, src)
        free_gc(d, gc)
        free_pixmap(d, pm)



def glx_proof(d):
    """Create a normal GLX context and check a rendered pbuffer pixel."""
    gl = C.CDLL("libGL.so.1")

    def gb(name, args, result=None):
        f = getattr(gl, name)
        f.argtypes, f.restype = args, result
        return f

    choose = gb("glXChooseFBConfig", [P, I, C.POINTER(I), C.POINTER(I)], C.POINTER(P))
    new = gb("glXCreateNewContext", [P, P, I, P, I], P)
    pbuffer = gb("glXCreatePbuffer", [P, P, C.POINTER(I)], UL)
    make = gb("glXMakeContextCurrent", [P, UL, UL, P], I)
    destroy_pbuffer = gb("glXDestroyPbuffer", [P, UL])
    destroy = gb("glXDestroyContext", [P, P])
    clear_color = gb("glClearColor", [C.c_float]*4)
    clear = gb("glClear", [U])
    finish = gb("glFinish", [])
    read = gb("glReadPixels", [I,I,I,I,U,U,P])
    getstring = gb("glGetString", [U], C.c_char_p)
    screen_id = bind("XDefaultScreen", [P])(d)
    attrs = (I * 9)(0x8010, 0x4, 0x8011, 0x1, 8, 8, 9, 8, 0)
    n = I()
    configs = choose(d, screen_id, attrs, C.byref(n))
    assert configs and n.value, "GLX pbuffer framebuffer config unavailable"
    pb = ctx = None
    try:
        ctx = new(d, configs[0], 0x8014, None, 1)
        sizes = (I * 5)(0x8041, 16, 0x8040, 16, 0)
        pb = pbuffer(d, configs[0], sizes)
        assert ctx and pb and make(d,pb,pb,ctx), "GLX context unavailable"
        clear_color(1,0,0,1)
        clear(0x4000)
        finish()
        pixel = (C.c_ubyte * 4)()
        read(0,0,1,1,0x1908,0x1401,pixel)
        assert tuple(pixel)[:3] == (255,0,0), tuple(pixel)
        renderer = getstring(0x1F01)
        assert renderer
        print("GLX_PIXEL_PASS",renderer.decode(errors="replace"),flush=True)
    finally:
        if ctx:
            make(d,0,0,None)
        if pb:
            destroy_pbuffer(d,pb)
        if ctx:
            destroy(d,ctx)
        xfree(configs)


def run(server, mode, args):
    with tempfile.TemporaryDirectory(prefix="xserver-lowmem-") as temp:
        td = Path(temp)
        num = display_number()
        display = f":{num}"
        auth = td / "Xauthority"
        auth.touch(mode=0o600)
        subprocess.run(["xauth", "-f", str(auth), "add", display, ".", secrets.token_hex(16)],
                       check=True, stdout=subprocess.DEVNULL)
        env = dict(os.environ, XAUTHORITY=str(auth), DISPLAY=display)
        old_auth = os.environ.get("XAUTHORITY")
        os.environ["XAUTHORITY"] = str(auth)
        screen = f"{args.width}x{args.height}x24"
        kdrive = server.name == "Xfake"
        geometry = ["-screen", screen] if kdrive else ["-screen", "0", screen]
        cmd = [str(server), display, "-nolisten", "tcp", "-auth", str(auth),
               mode, *geometry]
        if getattr(args, "glamor", False):
            cmd.append("-glamor")
        if getattr(args, "disable_glx", False):
            cmd.extend(("-extension", "GLX"))
        clients = []
        started = time.monotonic()
        proc = None
        try:
            with (td / "server.log").open("wb") as log:
                proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT)
                for _ in range(150):
                    if proc.poll() is not None:
                        raise RuntimeError((td / "server.log").read_text(errors="replace"))
                    d = open_display(display.encode())
                    if d:
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("test X server did not become ready")
                try:
                    for name in ("BIG-REQUESTS", "RENDER", "XFIXES", "RANDR", "XKEYBOARD"):
                        assert check_extension(d, name), f"missing extension {name}"
                    extensions = {name: check_extension(d, name) for name in ("GLX", "MIT-SHM",
                                  "XInputExtension", "Composite", "DAMAGE", "SECURITY")}
                finally:
                    close_display(d)
                idle = snapshot(proc.pid)
                for i in range(args.clients):
                    d = open_display(display.encode())
                    assert d, "failed to create client"
                    clients.append((d, None))
                    w = create_window(d, root(d), (i * 29) % 700, (i * 37) % 400,
                                      160, 100, 0, 0, 0xffffcc)
                    assert w
                    clients[-1] = (d, w)
                    map_window(d, w)
                    regular_workload(d, w, False)
                active = snapshot(proc.pid)
                t = time.monotonic()
                for d, w in clients:
                    regular_workload(d, w, True)
                    regular_workload(d, w, False)
                elapsed = time.monotonic() - t
                if getattr(args, "glyphs", False):
                    render_glyph_workload(*clients[0])
                if getattr(args, "glx_proof", False):
                    assert check_extension(clients[0][0],"GLX"), "GLX missing"
                    glx_proof(clients[0][0])
                after_large = snapshot(proc.pid)
                while clients:
                    d, _ = clients.pop()
                    close_display(d)
                after_close = snapshot(proc.pid)
                assert proc.poll() is None, "server terminated unexpectedly"
                result = dict(server=server.name, mode=mode, geometry=screen,
                              clients=args.clients, idle_pss_kib=idle, active_pss_kib=active,
                              after_large_pss_kib=after_large, after_close_pss_kib=after_close,
                              workload_sec=round(elapsed, 3), total_sec=round(time.monotonic()-started, 3),
                              extensions=extensions)
                print(json.dumps(result, sort_keys=True), flush=True)
                return result
        finally:
            while clients:
                close_display(clients.pop()[0])
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if old_auth is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old_auth


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("server", type=Path, help="built Xvfb (or Xfake) executable")
    p.add_argument("--clients", type=int, default=24)
    p.add_argument("--width", type=int, default=1024)
    p.add_argument("--height", type=int, default=600)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--glamor", action="store_true", help="exercise glamor on an accelerated test server")
    p.add_argument("--glyphs", action="store_true", help="test real Render glyph sets and atlas-sized batches")
    p.add_argument("--glx-proof", action="store_true", help="render and read back one GLX pbuffer pixel")
    p.add_argument("--disable-glx", action="store_true", help="disable GLX for a 2D reference")
    p.add_argument("--stock-reference", type=Path,
                   help="also measure a stock Xvfb (with -noreset and no lowmem options)")
    args = p.parse_args()
    if not (1 <= args.clients <= 48 and 1 <= args.runs <= 5
            and 800 <= args.width <= 1920 and 600 <= args.height <= 1080):
        p.error("bounded smoke test: 1ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã…â€œ48 clients, 1ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã…â€œ5 runs, 800x600ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã…â€œ1920x1080")
    server = args.server.resolve(strict=True)
    all_results = {mode: [] for mode in ("-normalmem", "-lowmem")}
    for _ in range(args.runs):
        for mode in all_results:
            all_results[mode].append(run(server, mode, args))
    if args.stock_reference:
        reference = args.stock_reference.resolve(strict=True)
        ref_args = argparse.Namespace(**vars(args))
        ref_args.glamor = False
        ref_args.glx_proof = False
        rows = [run(reference, "-noreset", ref_args) for _ in range(args.runs)]
        print("STOCK_REFERENCE_PSS_KIB", json.dumps({
            k: int(statistics.median(r[k] for r in rows)) for k in (
                "idle_pss_kib", "active_pss_kib", "after_large_pss_kib", "after_close_pss_kib")
        }, sort_keys=True))
    print("LOWMEM_PROTOCOL_PASS", json.dumps({
        mode: {k: int(statistics.median(r[k] for r in rows)) for k in (
            "idle_pss_kib", "active_pss_kib", "after_large_pss_kib", "after_close_pss_kib")}
        for mode, rows in all_results.items()}, sort_keys=True))


if __name__ == "__main__":
    main()
