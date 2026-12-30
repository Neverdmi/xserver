# Low-memory X server profiles

These profiles share the XLibre protocol implementation. They do not replace
X11 with a new protocol or change an installed system automatically.

| Profile | Display backends | Graphics |
| --- | --- | --- |
| `lowram` | Xfbdev (Linux framebuffer), Xmodesetting (DRM/KMS), Xfake/Xvfb for testing | CPU drawing; no GLX/DRI, no glamor |
| `modern` | Xorg, Xmodesetting, Xfbdev, Xfake/Xvfb | Full available accelerated Xorg path (GLX, DRI, glamor) |

Both profiles preserve XKB, input, RENDER, RANDR, XFIXES, MIT-SHM where
supported, client authentication, and the namespace/security extensions. The
lowram profile intentionally does not promise GPU-intensive applications.
Use the modern build for gaming, OpenGL applications and broader compatibility.

## Build without changing the installed X server

On Debian 13, the following development packages are sufficient for the two
profiles (these are build dependencies, not a list of resident services):

```sh
sudo apt install --no-install-recommends build-essential git meson ninja-build pkg-config \
  libx11-dev x11proto-dev xtrans-dev libpixman-1-dev libxfont-dev libxkbfile-dev \
  libxau-dev libxdmcp-dev libdrm-dev libgbm-dev libepoxy-dev libgl-dev libegl-dev \
  libxshmfence-dev libudev-dev libsystemd-dev libdbus-1-dev libpciaccess-dev \
  libxcvt-dev libbsd-dev libssl-dev libfontenc-dev mesa-common-dev libxext-dev libxfixes-dev \
  libxrandr-dev libxrender-dev libxi-dev libxtst-dev libxcb1-dev libxcb-xfixes0-dev \
  libxcb-render0-dev libxcb-shm0-dev libxcb-glx0-dev libxcb-keysyms1-dev \
  libxcb-icccm4-dev libxcb-image0-dev libxcb-util-dev libxcb-render-util0-dev \
  xauth x11-utils x11-xserver-utils xfonts-base x11-xkb-utils xkb-data
```

The current XLibre source requires newer protocol headers than stock Debian
13. Build its pinned upstream xorgproto release into a private directory
instead of replacing the system headers:

```sh
git clone --depth 1 --branch xorgproto-2026.1 \
  https://github.com/X11Libre/mirror.fdo.xorgproto.git ../xorgproto-2026.1
meson setup ../xorgproto-2026.1/build ../xorgproto-2026.1 \
  --prefix="$HOME/.local/xserver-deps"
meson install -C ../xorgproto-2026.1/build
export PKG_CONFIG_PATH="$HOME/.local/xserver-deps/share/pkgconfig:$HOME/.local/xserver-deps/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
```

On distributions already carrying these protocol headers no separate build
is necessary. Use separate build and installation directories:

```sh
meson setup build-lowram --native-file profiles/lowram.ini --prefix="$HOME/xserver-lowram"
meson compile -C build-lowram -j2
meson install -C build-lowram

meson setup build-modern --native-file profiles/modern.ini --prefix="$HOME/xserver-modern"
meson compile -C build-modern -j2
meson install -C build-modern
```

Do not replace the distro's Xorg before testing in an isolated VM or on a
spare local console. From a local logged-in TTY, after the private install,
check whether `/dev/dri/card0` or `/dev/fb0` exists. For example, to try the
KMS backend with WinUI without replacing Xorg:

```sh
startx "$HOME/win9x-ui/target/release/winui" session -- \
  "$HOME/xserver-lowram/bin/Xmodesetting" :1 -lowmem -nolisten tcp
```

Choose Xfbdev instead only if a framebuffer device is available. The
mode/device and permissions must be appropriate for the actual hardware;
the example has not been tested on a physical console yet. Return to the
existing Xorg session if the backend fails. Access to DRM, input and framebuffer devices must be
granted through the platform's normal permissions. Don't disable access
control. The lowram build can use the existing Xfbdev/Xmodesetting option
`-noshadow` when the selected output can safely be drawn into directly.
Rotation or incompatible framebuffer layouts still allocate a shadow.

## Test and measure

Use the freshly built virtual X server. This requires a working local UNIX
socket, an X11 font directory and access to the process PSS information:

```sh
python3 test/low-memory-smoke.py build-lowram/hw/vfb/Xvfb --clients 24 --runs 3
python3 test/low-memory-smoke.py build-lowram/hw/kdrive/fake/Xfake --clients 24 --runs 3
```

The script creates a private display with an authorization cookie, never
turns TCP on, and checks real pixel and 512 KiB property round trips.
It reports matched normal/low-memory measurements for the same server,
resolution and workload. Use the same workload with the modern Xvfb binary to
compare build dependencies and GLX support.

## What changes in the shared core

The `low_memory` Meson option defaults to false upstream, and both provided
profiles enable it. Any build can use `-lowmem` or `-normalmem` at startup.
This is a memory/throughput tradeoff, not a protocol restriction.

- Initial client I/O allocation is 4 KiB instead of 16 KiB.
- Idle input/output caches keep at most one buffer each, and discard
  cached buffers exceeding 8 KiB rather than 32 KiB.
- Buffers still grow for legitimate large requests and replies; no change
  to BIG-REQUESTS or client authentication.
- With glamor, low-memory mode reduces the glyph atlas from 1024Ã‚Â² to 512Ã‚Â²
  (subject to hardware limits) and the minimum stream vertex buffer from
  512 KiB to 128 KiB. Large glyphs and draw batches retain fallback/growth
  paths. For two fully allocated standard A8/ARGB atlases this reduces
  theoretical texture storage by 3.75 MiB; real driver allocations vary.
- A 1024x600 32-bit shadow buffer occupies about 2.34 MiB; avoid it where
  safe. An RGB565 framebuffer can use about 1.17 MiB at the same resolution.
  Real stride and alignment can increase those sizes.

X server PSS is the comparison metric; RSS includes shared libraries and
cannot be added across processes. Graphics allocations in the kernel/VRAM
are separate. The headless test servers do not exercise physical display
hardware; actual netbook and modern GPU measurements require real hardware.

## Initial verified results

Builds: both profiles compiled on Debian 13 x86-64 from XLibre 25.3.0
commit `62fa1397b` with the low-memory changes. The lowram profile also
compiled on Ubuntu WSL1, using the four configured build jobs.

Median PSS, KiB, from three sequential isolated runs at 1024x600x24,
24 clients, with real pixel readback and 512 KiB property round trips:

| Server / mode | Idle | Active | After large requests | After client exit |
| --- | ---: | ---: | ---: | ---: |
| Stock Ubuntu Xvfb, GLX enabled | 27874 | 28346 | 29242 | 29230 |
| Stock Ubuntu Xvfb, GLX disabled | 8633 | 9101 | 10001 | 9989 |
| XLibre lowram Xvfb, normal I/O | 6869 | 7329 | 8225 | 8209 |
| XLibre lowram Xvfb, low-memory I/O | 6873 | 7057 | 7657 | 7653 |
| XLibre lowram Xfake, normal I/O | 6958 | 7414 | 8310 | 8298 |
| XLibre lowram Xfake, low-memory I/O | 6958 | 7142 | 7742 | 7738 |

The small buffer/cache change alone lowered post-workload PSS by about
0.54 MiB; the large comparison with stock Xvfb comes mainly from the
smaller software-only server and graphics stack. Against stock Xvfb with GLX disabled, the lowram Xvfb uses about 20% less PSS at idle and 23% less after the workload. The stock comparison
is not like-for-like for 3D features: GLX is supported by stock Xvfb and
intentionally not by the lowram profile. The Xvfb/Xfake numbers do not
measure a physical KMS or framebuffer device or GPU/VRAM memory.

Tested extensions include BIG-REQUESTS, XKB, XInput, RENDER, RANDR,
XFIXES, MIT-SHM, Composite, DAMAGE and SECURITY; ordinary big image
and property transfers remained functional in low-memory mode.
Native DRM/KMS, 32-bit x86 builds, hardware OpenGL and a 512 MiB
physical machine still need separate real-device testing.

On the lightweight KDrive Xfake server at 1600x1000x24, the WinUI
application launch/resize suite passed all 22 application windows and four
Program Manager windows (server PSS 11032 KiB before and 12088 KiB after).
This uses a software-only virtual display, not real video hardware.

For the modern Xorg path, use matching XLibre input/video modules (for
example the separate libinput driver); KDrive includes its own Linux
input support. Do not replace an existing installed session just to test
this.

### Modern graphics verification

The modern profile built successfully on Ubuntu WSL1 with the smaller
glamor caches enabled. The modern Xfake server with `-glamor` exposed
GLX and passed real Render pixel checks using 301 distinct A8 and 301 ARGB
glyphs (including an oversized glyph), plus a real GLX pbuffer render and
red-pixel readback using Mesa llvmpipe. Three alternating runs in both
memory modes passed. The software renderer dominates memory: warmed
median server PSS was approximately 54 MiB at idle in both modes; after
the glyph/GLX workload, normal/low-memory PSS was 73663/74831 KiB.
The smaller GPU allocations do not guarantee lower process PSS with a
software driver; the hardware memory figure still needs measurement.
The modern virtual test without glamor used approximately 8 MiB idle
but did not advertise GLX in the WSL build without the classic DRI
GLX backend. Debian 13 provides its DRI headers in mesa-common-dev.

```sh
LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe LP_NUM_THREADS=2 \
  EGL_PLATFORM=surfaceless MESA_SHADER_CACHE_DISABLE=true \
  python3 test/low-memory-smoke.py build-modern/hw/kdrive/fake/Xfake \
  --clients 2 --runs 3 --glamor --glyphs --glx-proof
```

Software OpenGL tests are not evidence for GPU acceleration on a real
netbook or PC. Old systems running only 2D applications should use the
lowram profile; keep the modern profile for applications that require GL.
