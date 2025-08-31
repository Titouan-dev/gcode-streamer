# -*- coding: utf-8 -*-
"""
gcode_streamer_gui_3d.py

Tkinter GUI + visualisation 3D pour streamer un G-code vers une imprimante 3D via module MKS WiFi.
Fonctionnalités principales :
 - parsing G-code en couches (layer-by-layer)
 - visualisation 3D (matplotlib embed) avec représentation de la tête
 - visualisation en temps réel pendant l'impression (avancement ligne par ligne)
 - barre de progression générale + progression par couche
 - commandes manuelles : Home (G28), Disable motors (M18), et déplacements relatifs via flèches
 - reprise / resume log et reconnexion automatique

Dépendances :
 - Python 3.8+
 - matplotlib
 - tqdm (optionnel pour debug)

Usage : python gcode_streamer_gui_3d.py

Remarques : la visualisation 3D est une approximation (on trace simplement les positions X/Y des G0/G1)
pour des fichiers très volumineux il peut être nécessaire d'agréger ou d'échantillonner les points.
"""

import os
import socket
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# Matplotlib pour la 3D
import matplotlib
matplotlib.use('TkAgg')
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from mpl_toolkits.mplot3d import Axes3D  # noqa: F401

# -----------------------------------------
# CONFIG PAR DEFAUT
MKS_WIFI_IP = '192.168.1.122'
MKS_WIFI_PORT = 8080
CONNECT_DELAY = 2.0
LINE_DELAY = 0.08
RECV_TIMEOUT = 30.0
RESUME_FILE = 'resume.log'
REL_MOVE_STEP = 5.0  # mm par appui flèche
# -----------------------------------------


class GCodeParser:
    """Parse le G-code et construit une structure 'par couches'.
    Résultat accessible via :
      - layers: list of dict { 'z': float, 'points': [(x,y,z,line_idx), ...] }
      - commands: list of dict { 'line': str, 'x': x, 'y': y, 'z': z, 'layer': layer_idx }
    """

    def __init__(self):
        self.layers = []
        self.commands = []

    def parse(self, filepath, z_tol=1e-4):
        x = y = z = 0.0
        current_layer_z = None
        layer_map = {}

        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()

        for idx, raw in enumerate(lines):
            line = raw.strip()
            if not line or line.startswith(';'):
                # skip comments/empty
                self.commands.append({'line': line, 'x': None, 'y': None, 'z': None, 'layer': None})
                continue

            # simple tokenization
            toks = line.split()
            cmd = toks[0].upper()
            params = {}
            for t in toks[1:]:
                if len(t) > 1 and t[0].isalpha():
                    try:
                        params[t[0].upper()] = float(t[1:])
                    except ValueError:
                        continue

            # Only consider motion commands for geometry
            if cmd in ('G0', 'G1'):
                if 'X' in params:
                    x = params['X']
                if 'Y' in params:
                    y = params['Y']
                if 'Z' in params:
                    z = params['Z']

                # detect new layer when Z changed significantly
                if current_layer_z is None or abs(z - current_layer_z) > z_tol:
                    # create new layer entry
                    current_layer_z = z
                    layer_index = len(self.layers)
                    self.layers.append({'z': current_layer_z, 'points': []})
                    layer_map[current_layer_z] = layer_index
                else:
                    layer_index = layer_map[current_layer_z]

                point = (x, y, z, idx)
                self.layers[layer_index]['points'].append(point)
                self.commands.append({'line': line, 'x': x, 'y': y, 'z': z, 'layer': layer_index})
            else:
                # non motion command
                self.commands.append({'line': line, 'x': None, 'y': None, 'z': None, 'layer': None})

        return self.layers, self.commands


class GCodeStreamer:
    def __init__(self, ip, port, console_callback=None, progress_callback=None, visual_callback=None):
        self.ip = ip
        self.port = port
        self.sock = None
        self.stop_flag = False
        self.console_callback = console_callback or (lambda m: None)
        self.progress_callback = progress_callback or (lambda a, b: None)
        self.visual_callback = visual_callback or (lambda idx: None)

        self.current_cmd_idx = 0
        self.commands = []
        self.total_commands = 0
        self.parser = GCodeParser()
        self.lock = threading.Lock()

    def log(self, msg):
        timestamp = time.strftime('%H:%M:%S')
        self.console_callback(f"[{timestamp}] {msg}")

    def connect(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.log(f"Connexion à {self.ip}:{self.port}...")
        sock.connect((self.ip, self.port))
        sock.settimeout(RECV_TIMEOUT)
        time.sleep(CONNECT_DELAY)
        try:
            initial = sock.recv(1024).decode('utf-8', errors='ignore')
            if initial.strip():
                self.log(f"Message initial : {initial.strip()}")
        except socket.timeout:
            pass
        return sock

    def safe_send(self, cmd):
        try:
            self.sock.send(cmd.encode('utf-8'))
            return True
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            self.log(f"send failed: {e}")
            return False

    def load_gcode(self, filepath):
        self.layers, self.commands = self.parser.parse(filepath)
        self.total_commands = len(self.commands)
        self.log(f"G-code chargé: {os.path.basename(filepath)} | {len(self.layers)} couches | {self.total_commands} lignes parsed")
        self.current_cmd_idx = 0

    def save_resume(self):
        try:
            with open(RESUME_FILE, 'w') as f:
                f.write(str(self.current_cmd_idx))
        except Exception as e:
            self.log(f"Erreur save resume: {e}")

    def load_resume(self):
        if os.path.exists(RESUME_FILE):
            try:
                with open(RESUME_FILE, 'r') as f:
                    idx = int(f.read().strip())
                    self.current_cmd_idx = idx
                    self.log(f"Reprise depuis la commande index {idx}")
            except Exception as e:
                self.log(f"Erreur load resume: {e}")

    def stream(self):
        if not self.commands:
            self.log("Aucun G-code chargé.")
            return

        self.stop_flag = False
        try:
            self.sock = self.connect()
        except Exception as e:
            self.log(f"Erreur connexion: {e}")
            return

        self.load_resume()

        while self.current_cmd_idx < self.total_commands and not self.stop_flag:
            cmd_dict = self.commands[self.current_cmd_idx]
            line = cmd_dict['line']
            # skip empty/comment lines (they are in commands list with x=None)
            if not line or line.startswith(';'):
                self.current_cmd_idx += 1
                continue

            cmd = line + '\r\n'

            if not self.safe_send(cmd):
                self.log("⚠ Connexion perdue, tentative de reconnexion...")
                try:
                    self.sock.close()
                except:
                    pass
                time.sleep(2)
                try:
                    self.sock = self.connect()
                except Exception as e:
                    self.log(f"Impossible de reconnecter: {e}")
                    break
                continue

            # attendre 'ok' (ligne par ligne)
            buffer = ''
            got_ok = False
            while True:
                try:
                    chunk = self.sock.recv(1024).decode('utf-8', errors='ignore')
                    buffer += chunk
                    while '\n' in buffer:
                        resp, buffer = buffer.split('\n', 1)
                        resp = resp.strip()
                        if resp:
                            self.log(f"← {resp}")
                        if resp.lower().startswith('ok'):
                            got_ok = True
                            break
                    if got_ok:
                        break
                except socket.timeout:
                    self.log(f"! Timeout en attente de ok pour: {line}")
                    break

            # update indices and UI
            with self.lock:
                self.current_cmd_idx += 1
                self.progress_callback(self.current_cmd_idx, self.total_commands)
                # notify visual callback with current command index
                self.visual_callback(self.current_cmd_idx)
                self.save_resume()

            time.sleep(LINE_DELAY)

        self.log('Streaming terminé ou arrêté')
        try:
            self.sock.close()
        except:
            pass

    def send_manual(self, cmd):
        full_cmd = cmd.strip() + '\r\n'
        try:
            # if streaming and socket present, reuse. otherwise open temp socket.
            if getattr(self, 'sock', None):
                try:
                    self.sock.send(full_cmd.encode('utf-8'))
                    self.log(f"→ {cmd}")
                except Exception as e:
                    self.log(f"Erreur envoi via socket courant: {e}")
            else:
                temp = self.connect()
                temp.send(full_cmd.encode('utf-8'))
                self.log(f"→ {cmd} (temp)")
                try:
                    resp = temp.recv(1024).decode('utf-8', errors='ignore').strip()
                    if resp:
                        self.log(f"← {resp}")
                except socket.timeout:
                    pass
                temp.close()
        except Exception as e:
            self.log(f"Erreur send_manual: {e}")

    def move_relative(self, dx=0.0, dy=0.0, dz=0.0, step=REL_MOVE_STEP):
        # envoie G91 (mode relatif), un G0, puis G90 pour revenir en absolu
        moves = []
        s = step
        if dx:
            moves.append(f"G91")
            moves.append(f"G0 X{dx}")
            moves.append(f"G90")
        if dy:
            moves.append(f"G91")
            moves.append(f"G0 Y{dy}")
            moves.append(f"G90")
        if dz:
            moves.append(f"G91")
            moves.append(f"G0 Z{dz}")
            moves.append(f"G90")

        for m in moves:
            self.send_manual(m)
            time.sleep(0.05)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title('MKS WiFi G-code Streamer - 3D')
        self.geometry('1200x800')

        # backend
        self.streamer = GCodeStreamer(MKS_WIFI_IP, MKS_WIFI_PORT,
                                      console_callback=self.console_log,
                                      progress_callback=self.update_progress,
                                      visual_callback=self.on_visual_update)

        # UI layout
        self.create_widgets()

        # keyboard bindings for arrow control
        self.bind('<Up>', lambda e: self.on_arrow(0, REL_MOVE_STEP))
        self.bind('<Down>', lambda e: self.on_arrow(0, -REL_MOVE_STEP))
        self.bind('<Left>', lambda e: self.on_arrow(-REL_MOVE_STEP, 0))
        self.bind('<Right>', lambda e: self.on_arrow(REL_MOVE_STEP, 0))

    def create_widgets(self):
        # top frame: left = 3D canvas, right = controls
        top = tk.Frame(self)
        top.pack(fill='both', expand=True, padx=8, pady=8)

        left = tk.Frame(top)
        left.pack(side='left', fill='both', expand=True)

        right = tk.Frame(top, width=300)
        right.pack(side='right', fill='y')

        # Matplotlib 3D figure
        self.fig = Figure(figsize=(8, 6))
        self.ax = self.fig.add_subplot(111, projection='3d')
        self.ax.set_xlabel('X')
        self.ax.set_ylabel('Y')
        self.ax.set_zlabel('Z')
        self.ax.set_title('Représentation 3D')
        self.canvas = FigureCanvasTkAgg(self.fig, master=left)
        self.canvas.get_tk_widget().pack(fill='both', expand=True)

        # Controls (right column)
        tk.Label(right, text='Chargement / Contrôle', font=('Arial', 12, 'bold')).pack(pady=6)
        tk.Button(right, text='Charger G-code', command=self.choose_file).pack(fill='x', padx=6, pady=4)
        tk.Button(right, text='Démarrer', command=self.start_stream).pack(fill='x', padx=6, pady=4)
        tk.Button(right, text='Arrêter', command=self.stop_stream).pack(fill='x', padx=6, pady=4)
        tk.Button(right, text='🏠 Home (G28)', command=lambda: threading.Thread(target=self.streamer.send_manual, args=("G28",), daemon=True).start()).pack(fill='x', padx=6, pady=4)
        tk.Button(right, text='🔓 Désactiver moteurs (M18)', command=lambda: threading.Thread(target=self.streamer.send_manual, args=("M18",), daemon=True).start()).pack(fill='x', padx=6, pady=4)

        # Arrow controls
        arrow_frame = tk.LabelFrame(right, text='Déplacements relatifs')
        arrow_frame.pack(fill='x', padx=6, pady=8)
        btn_up = tk.Button(arrow_frame, text='↑', command=lambda: self.on_arrow(0, REL_MOVE_STEP))
        btn_up.grid(row=0, column=1, padx=6, pady=2)
        btn_left = tk.Button(arrow_frame, text='←', command=lambda: self.on_arrow(-REL_MOVE_STEP, 0))
        btn_left.grid(row=1, column=0, padx=6, pady=2)
        btn_right = tk.Button(arrow_frame, text='→', command=lambda: self.on_arrow(REL_MOVE_STEP, 0))
        btn_right.grid(row=1, column=2, padx=6, pady=2)
        btn_down = tk.Button(arrow_frame, text='↓', command=lambda: self.on_arrow(0, -REL_MOVE_STEP))
        btn_down.grid(row=2, column=1, padx=6, pady=2)

        # Layer slider
        self.layer_var = tk.IntVar(value=0)
        self.layer_slider = ttk.Scale(right, from_=0, to=0, orient='horizontal', command=self.on_layer_slide)
        self.layer_slider.pack(fill='x', padx=6, pady=6)
        self.layer_label = tk.Label(right, text='Couche : 0 / 0')
        self.layer_label.pack()

        # Progress
        self.progress = ttk.Progressbar(right, length=200, mode='determinate')
        self.progress.pack(padx=6, pady=10)
        self.progress_label = tk.Label(right, text='Progression : 0%')
        self.progress_label.pack()

        # Log bottom
        bottom = tk.Frame(self)
        bottom.pack(fill='both', expand=False, padx=8, pady=4)
        tk.Label(bottom, text='LOG').pack(anchor='w')
        self.console = tk.Text(bottom, height=8, bg='black', fg='lime', state='disabled')
        self.console.pack(fill='x', expand=True)

    def choose_file(self):
        filepath = filedialog.askopenfilename(filetypes=[('G-code files', '*.gcode'), ('All', '*.*')])
        if not filepath:
            return
        self.streamer.load_gcode(filepath)
        # update layer slider range
        n = len(self.streamer.layers)
        if n == 0:
            messagebox.showwarning('Parsing', 'Aucune couche détectée dans ce G-code.')
            return
        self.layer_slider.config(to=max(0, n-1))
        self.layer_label.config(text=f'Couche : 0 / {n-1}')
        self.draw_full_preview()

    def draw_full_preview(self):
        # draw all layers faint + highlight first layer
        self.ax.cla()
        self.ax.set_xlabel('X')
        self.ax.set_ylabel('Y')
        self.ax.set_zlabel('Z')
        self.ax.set_title('Représentation 3D')

        layers = self.streamer.layers
        if not layers:
            self.canvas.draw()
            return

        # compute bounds
        all_x = []
        all_y = []
        all_z = []
        for L in layers:
            for (x, y, z, idx) in L['points']:
                all_x.append(x)
                all_y.append(y)
                all_z.append(z)

        if all_x:
            self.ax.set_xlim(min(all_x), max(all_x))
            self.ax.set_ylim(min(all_y), max(all_y))
            self.ax.set_zlim(min(all_z), max(all_z))

        # plot faint lines per layer
        for i, L in enumerate(layers):
            xs = [p[0] for p in L['points']]
            ys = [p[1] for p in L['points']]
            zs = [p[2] for p in L['points']]
            if len(xs) > 1:
                self.ax.plot(xs, ys, zs, alpha=0.25)

        # draw nozzle at start
        first = layers[0]['points'][0]
        self.nozzle_scatter = self.ax.scatter([first[0]], [first[1]], [first[2]], color='red', s=50)
        self.canvas.draw()

    def on_layer_slide(self, val):
        idx = int(float(val))
        self.layer_var.set(idx)
        n = len(self.streamer.layers)
        self.layer_label.config(text=f'Couche : {idx} / {max(0, n-1)}')
        self.draw_layer(idx)

    def draw_layer(self, idx, upto_point=None):
        """Dessine uniquement la couche idx. upto_point = index within layer to draw partial layer."""
        self.ax.cla()
        self.ax.set_xlabel('X')
        self.ax.set_ylabel('Y')
        self.ax.set_zlabel('Z')
        self.ax.set_title(f'Couche {idx}')

        layers = self.streamer.layers
        if not layers or idx >= len(layers):
            self.canvas.draw()
            return

        L = layers[idx]
        xs = [p[0] for p in L['points']]
        ys = [p[1] for p in L['points']]
        zs = [p[2] for p in L['points']]

        if upto_point is None:
            upto = len(xs)
        else:
            upto = min(len(xs), upto_point)

        if upto > 1:
            self.ax.plot(xs[:upto], ys[:upto], zs[:upto], linewidth=2)

        # draw rest of layer faint
        if upto < len(xs):
            self.ax.plot(xs[upto:], ys[upto:], zs[upto:], alpha=0.2)

        # draw nozzle at last drawn point
        if upto > 0:
            nx, ny, nz, _ = L['points'][upto - 1]
            self.ax.scatter([nx], [ny], [nz], color='red', s=60)

        # set axes limits to whole model for stability
        all_x = [p[0] for L in layers for p in L['points']]
        all_y = [p[1] for L in layers for p in L['points']]
        all_z = [p[2] for L in layers for p in L['points']]
        if all_x:
            self.ax.set_xlim(min(all_x), max(all_x))
            self.ax.set_ylim(min(all_y), max(all_y))
            self.ax.set_zlim(min(all_z), max(all_z))

        self.canvas.draw()

    def start_stream(self):
        if not self.streamer.commands:
            messagebox.showwarning('Aucun fichier', "Charge d'abord un G-code.")
            return
        t = threading.Thread(target=self.streamer.stream, daemon=True)
        t.start()

    def stop_stream(self):
        self.streamer.stop_flag = True
        self.console_log('🛑 Arrêt demandé')

    def console_log(self, msg):
        self.console.config(state='normal')
        self.console.insert('end', msg + '\n')
        self.console.see('end')
        self.console.config(state='disabled')

    def update_progress(self, current, total):
        percent = int((current / total) * 100) if total else 0
        self.progress['value'] = percent
        self.progress_label.config(text=f'Progression : {percent}% ({current}/{total})')
        # update layer slider to the layer of current command
        if 0 <= current - 1 < len(self.streamer.commands):
            cmd = self.streamer.commands[current - 1]
            layer_idx = cmd.get('layer') if cmd else None
            if layer_idx is not None:
                # find position within layer for layer progress
                layer_points = self.streamer.layers[layer_idx]['points']
                # find how many points in layer have index <= current command index
                upto = 0
                for p in layer_points:
                    if p[3] <= current:
                        upto += 1
                # update slider and draw partial
                self.layer_slider.set(layer_idx)
                self.layer_label.config(text=f'Couche : {layer_idx} / {max(0, len(self.streamer.layers)-1)}')
                self.draw_layer(layer_idx, upto_point=upto)

    def on_visual_update(self, cmd_idx):
        # called from streamer thread; schedule update in main thread
        self.after(1, lambda: self.update_visual(cmd_idx))

    def update_visual(self, cmd_idx):
        # update nozzle position using commands list
        if 0 <= cmd_idx - 1 < len(self.streamer.commands):
            cmd = self.streamer.commands[cmd_idx - 1]
            x = cmd.get('x')
            y = cmd.get('y')
            z = cmd.get('z')
            layer = cmd.get('layer')
            if x is not None and y is not None and z is not None:
                # draw current layer partial at appropriate index
                L = self.streamer.layers[layer]
                # count upto index in layer
                upto = 0
                for p in L['points']:
                    if p[3] <= cmd_idx:
                        upto += 1
                self.layer_slider.set(layer)
                self.draw_layer(layer, upto_point=upto)

    def on_arrow(self, dx, dy):
        # dx, dy in mm
        threading.Thread(target=self.streamer.move_relative, args=(dx, dy, 0.0, REL_MOVE_STEP), daemon=True).start()


if __name__ == '__main__':
    app = App()
    app.mainloop()
