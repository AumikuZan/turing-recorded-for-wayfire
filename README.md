# Turing Recorded for Wayfire

Backend independiente, comandos y perfiles de codificación del grabador de pantalla de Turing Linux, preparado para **Wayfire** (y cualquier compositor Wayland basado en `wlroots`).

No incluye módulos visuales ni dependencias de GTK/Qt: trae únicamente la lógica en Python estándar (`screen_recorder.py`), una CLI lista para pruebas o atajos (`turing-recorder`) y la referencia de comandos para que quien desarrolle la interfaz la conecte como prefiera.

---

## Contenido del repositorio

- `screen_recorder.py`: módulo Python 3 sin dependencias externas (solo biblioteca estándar). Incluye detección de compositor e IPC nativo de Wayfire (`$WAYFIRE_SOCKET`), perfiles de grabación, cámara virtual `v4l2loopback`, capturas con `grim`/`slurp`/`wl-copy` y controlador `ScreenRecorder`.
- `turing-recorder`: interfaz de línea de comandos ejecutable sobre `screen_recorder.py`.
- `LICENSE`: PolyForm Noncommercial 1.0.0 (uso gratuito para fines no comerciales).

### Uso rápido desde la CLI

```bash
# Ver compositor detectado, monitores y estado de la cámara virtual (soporta --json)
./turing-recorder info

# Listar perfiles disponibles y tamaño estimado
./turing-recorder profiles

# Grabar pantalla completa con perfil Rápido (60 FPS) o Medio (30 FPS)
./turing-recorder record --profile rapido
./turing-recorder record --profile medio --area region --audio system

# Ver el comando exacto sin ejecutarlo
./turing-recorder record --profile placebo --dry-run

# Transmitir pantalla o región a la cámara virtual (Discord, OBS, Meet, etc.)
./turing-recorder stream --fps 30
./turing-recorder stream --area region --fps 30

# Captura de pantalla (región o pantalla completa)
./turing-recorder screenshot --area region
./turing-recorder screenshot --area fullscreen --format jpeg --cursor

# Detener cualquier grabación o transmisión en curso sin corromper el archivo
./turing-recorder stop
```

---

## 1. Requisitos del sistema

Paquetes necesarios en el compositor destino:
- `python3` (para usar `screen_recorder.py` / `turing-recorder`; opcional si solo se llaman los comandos directos)
- `wf-recorder` (grabación de video y salida a cámara virtual `v4l2`)
- `grim` (capturas de pantalla)
- `slurp` (selección interactiva de región)
- `wl-clipboard` (`wl-copy` para copiar capturas al portapapeles)
- `wireplumber` (`wpctl` para resolver nodos de audio en PipeWire)
- `v4l2loopback` (módulo de kernel para transmitir pantalla como cámara virtual a apps)
- `wlr-randr` (opcional, respaldo para listar monitores si no se usa el IPC de Wayfire)

---

## 2. Perfiles de grabación preconfigurados

Todos usan `libx264` + `yuv420p` y omiten `-D` (`--no-damage`) para que solo se codifiquen cuadros cuando hay cambios reales en pantalla (reduce el uso de CPU y evita lag).

| Perfil | Códec | Control de tasa | CRF | Preset | Tune | B-Frames | Píxel | Audio | Uso |
|---|---|---|---|---|---|---|---|---|---|
| **Rápido** | `libx264` | CRF | `30` | `superfast` | `film` | `2` | `yuv420p` | `96k` | Mínimo uso de CPU / 60 FPS sin tirones |
| **Medio** *(default)* | `libx264` | CRF | `26` | `faster` | `film` | `2` | `yuv420p` | `128k` | Equilibrado (~5–18 MB/min a 1080p30) |
| **Calidad** | `libx264` | CRF | `22` | `fast` | `film` | `3` | `yuv420p` | `192k` | Alta nitidez para demos y texto |
| **Placebo** | `libx264` | CRF | `18` | `slow` | `film` | `4` | `yuv420p` | `256k` | Máxima compresión y calidad (alto CPU) |

### Comandos listos por perfil

*(Todos incluyen `-p threads=4` para limitar los buffers de lookahead de `x264` y mantener la RAM baja — ~266 MB en lugar de >900 MB en CPUs con muchos hilos).*

**Rápido (30 o 60 FPS):**
```bash
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=superfast -p crf=30 -p tune=film -b 2 -r 60 -f salida.mp4
```

**Medio (predeterminado):**
```bash
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=faster -p crf=26 -p tune=film -b 2 -r 30 -f salida.mp4
```

**Calidad:**
```bash
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=fast -p crf=22 -p tune=film -b 3 -r 30 -f salida.mp4
```

**Placebo:**
```bash
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=slow -p crf=18 -p tune=film -b 4 -r 30 -f salida.mp4
```

### Modificadores opcionales (combinables con cualquier perfil)

- **Monitor específico**: añadir `-o <NOMBRE_MONITOR>` (ej. `-o HDMI-A-1` o `-o DP-1`).
- **Región seleccionada**: añadir `-g "$(slurp)"` (en lugar de `-o`).
- **Audio del sistema (PipeWire)**:
  ```bash
  SINK_NODE=$(wpctl inspect @DEFAULT_AUDIO_SINK@ | sed -n 's/.*node\.name = "\([^"]*\)".*/\1/p' | head -n1)
  # Añadir al comando wf-recorder:
  --audio="${SINK_NODE}.monitor" -C aac -P b=128k
  ```
- **Audio del micrófono (PipeWire)**:
  ```bash
  SRC_NODE=$(wpctl inspect @DEFAULT_AUDIO_SOURCE@ | sed -n 's/.*node\.name = "\([^"]*\)".*/\1/p' | head -n1)
  # Añadir al comando wf-recorder:
  --audio="${SRC_NODE}" -C aac -P b=128k
  ```
- **CRF con tope de bitrate (`crf_capped`, ej. 4000 kbps)**:
  ```bash
  -p x264-params=vbv-maxrate=4000:vbv-bufsize=8000
  ```
- **Bitrate constante (`cbr`, ej. 4000 kbps, quitando `-p crf=...`)**:
  ```bash
  -p x264-params=bitrate=4000:vbv-maxrate=4000:vbv-bufsize=8000
  ```
- **H.265 (`libx265`)**:
  - Nota de `wf-recorder 0.6.0`: **NO pasar `-b <bframes>`** al usar `-c libx265` con `preset`/`crf`, o el proceso falla al iniciar.
  - Para tope/CBR en H.265 usar `-p x265-params=...`.
- **Aceleración por GPU (para 60 FPS con ~0% CPU)**:
  - Intel / AMD (VAAPI): `wf-recorder -y -c h264_vaapi -d /dev/dri/renderD128 -p qp=24 -r 60 -f salida.mp4`
  - NVIDIA (NVENC): `wf-recorder -y -c h264_nvenc -p preset=p4 -p cq=24 --no-dmabuf -r 60 -f salida.mp4`

> **Cómo detener la grabación sin corromper el MP4**: enviar siempre `SIGINT` (`kill -INT <PID>` o `pkill -INT -x wf-recorder`) y esperar a que termine de escribir el encabezado del archivo.

---

## 3. Transmitir pantalla a apps (Cámara virtual `v4l2loopback`)

Permite compartir pantalla o una región hacia cualquier app (Discord, Firefox/Chrome, Meet, Zoom, OBS, Telegram o apps XWayland/Wine) sin compresión en CPU.

### 1) Cargar la cámara virtual (una sola vez por arranque)
```bash
sudo modprobe v4l2loopback video_nr=10 card_label="Turing Screen Stream" exclusive_caps=1
```
*(El parámetro `exclusive_caps=1` es obligatorio para que Chromium, Electron, Discord y Firefox detecten el dispositivo).*

Persistencia en NixOS:
```nix
boot.kernelModules = [ "v4l2loopback" ];
boot.extraModprobeConfig = ''
  options v4l2loopback video_nr=10 card_label="Turing Screen Stream" exclusive_caps=1
'';
```

Persistencia en Linux estándar:
```ini
# /etc/modules-load.d/v4l2loopback.conf
v4l2loopback

# /etc/modprobe.d/v4l2loopback.conf
options v4l2loopback video_nr=10 card_label="Turing Screen Stream" exclusive_caps=1
```

### 2) Comandos de transmisión
- **Monitor completo (30 FPS, raw YUV420p, cuadros constantes con `-D`)**:
  ```bash
  wf-recorder -m v4l2 -c rawvideo -x yuv420p -D -r 30 -f /dev/video10 -o <MONITOR>
  ```
- **Región seleccionada**:
  ```bash
  wf-recorder -m v4l2 -c rawvideo -x yuv420p -D -r 30 -f /dev/video10 -g "$(slurp)"
  ```
- **Detener transmisión**:
  ```bash
  pkill -INT -x wf-recorder
  ```

---

## 4. Capturas de pantalla (`grim` + `slurp` + `wl-copy`)

- **Pantalla completa (PNG, nivel 6)**:
  ```bash
  grim -t png -l 6 -o <MONITOR> captura.png
  ```
- **Región seleccionada (PNG + portapapeles)**:
  ```bash
  grim -t png -l 6 -g "$(slurp)" captura.png && wl-copy < captura.png
  ```
- **JPEG ligero (calidad 92) incluyendo cursor (`-c`)**:
  ```bash
  grim -t jpeg -q 92 -c -g "$(slurp)" captura.jpg
  ```

---

## 5. Integración específica para Wayfire

### Plugins en `wayfire.ini`
```ini
[core]
plugins = ... ipc ipc-rules ...
```

### Consultar el monitor enfocado desde el socket IPC de Wayfire (`$WAYFIRE_SOCKET`)
El socket usa framing binario: 4 bytes little-endian con la longitud del JSON + payload JSON UTF-8:
```python
import json, os, socket, struct

def wayfire_focused_output():
    sock_path = os.environ.get("WAYFIRE_SOCKET")
    if not sock_path:
        return None
    payload = json.dumps({"method": "window-rules/get-focused-output", "data": {}}).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        s.connect(sock_path)
        s.sendall(struct.pack("<I", len(payload)) + payload)
        size = struct.unpack("<I", s.recv(4))[0]
        data = json.loads(s.recv(size).decode())
    info = data.get("info", data)
    return info.get("name")
```
Respaldo genérico sin IPC: `wlr-randr --json` o `wf-recorder -L`.

### Portal nativo de ScreenCast en Wayfire
Instalar `xdg-desktop-portal`, `xdg-desktop-portal-wlr` y `xdg-desktop-portal-gtk`, y crear `~/.config/xdg-desktop-portal/wayfire-portals.conf`:
```ini
[preferred]
default = gtk
org.freedesktop.impl.portal.ScreenCast = wlr
org.freedesktop.impl.portal.Screenshot = wlr
```
Exportar entorno al iniciar sesión en Wayfire:
```bash
dbus-update-activation-environment --systemd WAYLAND_DISPLAY XDG_CURRENT_DESKTOP=wayfire WAYFIRE_SOCKET
```

---

## 6. Cómo probar todo en una sesión Wayland activa

### Prueba 1: Listar monitores disponibles
```bash
wf-recorder -L
```

### Prueba 2: Grabar 4 segundos con el perfil Rápido y verificar el video
```bash
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=superfast -p crf=30 -p tune=film -b 2 -r 30 -f /tmp/test_rapido.mp4 &
PID=$!
sleep 4
kill -INT "$PID"
wait "$PID"
ls -lh /tmp/test_rapido.mp4
```

### Prueba 3: Grabar 4 segundos con audio del sistema
```bash
SINK=$(wpctl inspect @DEFAULT_AUDIO_SINK@ | sed -n 's/.*node\.name = "\([^"]*\)".*/\1/p' | head -n1)
wf-recorder -y -x yuv420p -c libx264 -p threads=4 -p preset=faster -p crf=26 -p tune=film -b 2 -r 30 \
  --audio="${SINK}.monitor" -C aac -P b=128k -f /tmp/test_audio.mp4 &
PID=$!
sleep 4
kill -INT "$PID"
wait "$PID"
ls -lh /tmp/test_audio.mp4
```

### Prueba 4: Captura instantánea
```bash
grim -t png -l 6 /tmp/test_captura.png && ls -lh /tmp/test_captura.png
```

### Prueba 5: Transmitir pantalla a cámara virtual y comprobar señal
```bash
sudo modprobe v4l2loopback video_nr=10 card_label="Turing Screen Stream" exclusive_caps=1
wf-recorder -m v4l2 -c rawvideo -x yuv420p -D -r 30 -f /dev/video10 &
# Ahora abre Discord, OBS, Meet o una prueba con mpv:
mpv av://v4l2:/dev/video10 --profile=low-latency
# Al terminar:
pkill -INT -x wf-recorder
```

---

## 7. Referencia de consumo real (1920×1080, con `-p threads=4`)

Medido en sesión Wayland real (escritorio normal sin `-D`):

| Perfil | FPS | CPU (de 1 hilo) | RAM (`VmRSS`) | Comparado sin `threads=4` |
|---|---|---|---|---|
| **Rápido** (`superfast`, CRF 30) | 60 | ~57% | **266 MB** | antes 948 MB (**−72%**) |
| **Medio** (`faster`, CRF 26) | 30 | ~40% | **404 MB** | antes 1,062 MB (**−62%**) |
| **Placebo** (`slow`, CRF 18) | 30 | ~41%* | **664 MB** | antes 1,321 MB (**−50%**) |

*\*En movimiento intenso/juegos `placebo` (`preset=slow`) aumenta mucho la carga de CPU; para 60 FPS en juegos usar **Rápido** o aceleración por GPU (`h264_vaapi` / `h264_nvenc --no-dmabuf`).*
