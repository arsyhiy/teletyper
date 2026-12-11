#!/usr/bin/env python3
"""Altair UART console over raw TCP (default 127.0.0.1:8765)."""

import argparse
import select
import socket
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_BAUD = 300
NO_DATA_WARN_SECONDS = 5.0


def _hexdump(data, limit=32):
    head = data[:limit]
    s = " ".join(f"{b:02X}" for b in head)
    if len(data) > limit:
        s += " …"
    return s


class Teletyper:
    def __init__(self, root, host, port, baud):
        self.root = root
        self.host = host
        self.port = port
        self.byte_delay = (10.0 / baud) if baud > 0 else 0.0

        self.legacy_newlines = False
        self.sock = None
        self.connected = threading.Event()
        self.stop_event = threading.Event()
        self.send_lock = threading.Lock()
        self.closed = False
        self.tape_thread = None
        self.last_rx_time = 0.0
        self.total_rx = 0
        self.total_tx = 0

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(50, self._poll_socket)
        self.root.after(1000, self._update_status)

    # ---------- UI ----------

    def _build_ui(self):
        self.root.title("Altair Teletyper")
        frame = ttk.Frame(self.root, padding=8)
        frame.pack(fill="both", expand=True)

        # top: connection
        top = ttk.Frame(frame)
        top.pack(fill="x")
        self.status_var = tk.StringVar(
            value=f"Disconnected — click Connect to start ({self.host}:{self.port})"
        )
        ttk.Label(top, textvariable=self.status_var).pack(side="left", anchor="w")
        self.disconnect_btn = ttk.Button(
            top, text="Disconnect", command=self.disconnect, state="disabled"
        )
        self.disconnect_btn.pack(side="right", padx=(4, 0))
        self.connect_btn = ttk.Button(top, text="Connect", command=self.connect)
        self.connect_btn.pack(side="right")

        self.output = scrolledtext.ScrolledText(
            frame, width=80, height=22, wrap="char", state="disabled"
        )
        self.output.pack(fill="both", expand=True, pady=(8, 0))

        # input line
        inrow = ttk.Frame(frame)
        inrow.pack(fill="x", pady=(8, 0))
        ttk.Label(inrow, text=">", width=2).pack(side="left")
        self.entry = ttk.Entry(inrow)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self._on_enter)
        self.entry.bind("<KP_Enter>", self._on_enter)
        self.entry.bind("<Control-c>", self._on_ctrl_c)
        self.entry.bind("<Control-C>", self._on_ctrl_c)
        ttk.Button(inrow, text="Send", command=self._on_enter).pack(
            side="right", padx=(4, 0)
        )

        hint = ttk.Label(
            frame,
            text="Type a line, Enter sends it + CR. Ctrl+C = BASIC break.",
            foreground="#666",
        )
        hint.pack(fill="x", pady=(4, 0))

        # controls
        ctrl = ttk.Frame(frame)
        ctrl.pack(fill="x", pady=(8, 0))
        ttk.Button(ctrl, text="Send tape…", command=self.load_tape).pack(side="left")
        self.stop_tape_btn = ttk.Button(
            ctrl, text="Stop tape", command=self.stop_tape, state="disabled"
        )
        self.stop_tape_btn.pack(side="left", padx=(4, 0))
        self.debug_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            ctrl, text="Show debug", variable=self.debug_var, command=self._toggle_debug
        ).pack(side="right", padx=(0, 12))
        ttk.Button(ctrl, text="Clear", command=self.clear_output).pack(side="right")
        ttk.Button(ctrl, text="Save log…", command=self.save_log).pack(
            side="right", padx=(0, 4)
        )

        # debug panel
        self.debug_frame = ttk.Frame(frame)
        self.debug_text = tk.Text(
            self.debug_frame, height=6, wrap="none",
            font=("TkFixedFont", 9), state="disabled",
        )
        self.debug_text.pack(fill="x")

        self.entry.focus_set()

    def _toggle_debug(self):
        if self.debug_var.get():
            self.debug_frame.pack(fill="x", pady=(8, 0))
        else:
            self.debug_frame.pack_forget()

    def _debug(self, tag, data):
        if not self.debug_var.get():
            return
        if isinstance(data, bytes):
            payload = _hexdump(data)
            text = data.decode("ascii", errors="replace")
            text = text.replace("\r", "\\r").replace("\n", "\\n")
            payload += f'   "{text}"'
            count = len(data)
        else:
            payload = str(data)
            count = 0
        line = f"{tag:>2s} {count:>4d}  {payload}\n" if count else f"{tag:>2s}       {payload}\n"
        self.debug_text.configure(state="normal")
        self.debug_text.insert("end", line)
        self.debug_text.see("end")
        self.debug_text.configure(state="disabled")

    # ---------- connection ----------

    def connect(self):
        if self.connected.is_set():
            return
        try:
            sock = socket.create_connection((self.host, self.port), timeout=2)
            sock.setblocking(True)
        except OSError as e:
            messagebox.showerror(
                "Teletyper", f"Cannot connect to {self.host}:{self.port}\n{e}"
            )
            return
        self.sock = sock
        self.connected.set()
        self.last_rx_time = time.monotonic()
        self.total_rx = 0
        self.total_tx = 0
        self.connect_btn.configure(state="disabled")
        self.disconnect_btn.configure(state="normal")
        self._debug("--", f"connected to {self.host}:{self.port}")
        self.entry.focus_set()

    def disconnect(self):
        was = self.connected.is_set()
        self.connected.clear()
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if was:
            self._debug("--", "disconnected")
        if not self.closed:
            self.connect_btn.configure(state="normal")
            self.disconnect_btn.configure(state="disabled")
            self.entry.focus_set()

    # ---------- input ----------

    def _on_enter(self, event=None):
        if not self.connected.is_set():
            self._append_output("\n[not connected — click Connect first]\n")
            return "break"
        text = self.entry.get().upper()
        self.entry.delete(0, "end")
        self._send(text.encode("ascii", errors="replace") + b"\r")
        return "break"

    def _on_ctrl_c(self, event=None):
        if self.connected.is_set():
            self._send(b"\x03")
        return "break"

    # ---------- send ----------

    def _send(self, data):
        if not self.connected.is_set():
            return False
        with self.send_lock:
            sock = self.sock
            if sock is None:
                return False
            try:
                sock.sendall(data)
            except OSError as e:
                self._debug("!!", f"send error: {e}")
                self.root.after(0, self.disconnect)
                return False
            self.total_tx += len(data)
            self._debug("TX", data)
            return True

    # ---------- receive ----------

    def _poll_socket(self):
        if self.closed:
            return
        if self.connected.is_set():
            sock = self.sock
            if sock is not None:
                try:
                    ready, _, _ = select.select([sock], [], [], 0)
                    if ready:
                        data = sock.recv(4096)
                        if not data:
                            self._debug("--", "peer closed connection")
                            self.disconnect()
                        else:
                            self.last_rx_time = time.monotonic()
                            self.total_rx += len(data)
                            self._debug("RX", data)
                            self._append_output(data)
                except (OSError, ValueError) as e:
                    self._debug("!!", f"recv error: {e}")
                    self.disconnect()
        self.root.after(50, self._poll_socket)

    def _append_output(self, data):
        text = data.decode("ascii", errors="replace")
        self.output.configure(state="normal")
        if self.legacy_newlines:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            self.output.insert("end", text)
        else:
            for char in text:
                if char == "\r":
                    self.output.mark_set("insert", "insert linestart")
                    self.output.delete("insert", "insert lineend")
                elif char == "\n":
                    self.output.insert("end", "\n")
                else:
                    self.output.insert("insert", char)
        self.output.see("end")
        self.output.configure(state="disabled")

    # ---------- status ----------

    def _update_status(self):
        if self.closed:
            return
        if self.connected.is_set():
            idle = time.monotonic() - self.last_rx_time
            stats = f"TX {self.total_tx}B · RX {self.total_rx}B"
            if idle > NO_DATA_WARN_SECONDS:
                self.status_var.set(
                    f"Connected {self.host}:{self.port} — NO RX for {idle:.0f}s "
                    f"({stats}) — emulator sends nothing?"
                )
            else:
                self.status_var.set(f"Connected {self.host}:{self.port} — {stats}")
        else:
            self.status_var.set(
                f"Disconnected — click Connect to start ({self.host}:{self.port})"
            )
        self.root.after(1000, self._update_status)

    # ---------- tape ----------

    def load_tape(self):
        if not self.connected.is_set():
            messagebox.showerror("Teletyper", "Connect first.")
            return
        if self.tape_thread is not None and self.tape_thread.is_alive():
            messagebox.showinfo("Teletyper", "Tape transmission already running.")
            return
        filename = filedialog.askopenfilename(
            title="Select raw byte stream (sent verbatim)",
            filetypes=(("All files", "*"),),
        )
        if not filename:
            return
        try:
            data = Path(filename).read_bytes()
        except OSError as e:
            messagebox.showerror("Teletyper", f"Cannot read file: {e}")
            return
        self.stop_event.clear()
        self.stop_tape_btn.configure(state="normal")
        self.tape_thread = threading.Thread(
            target=self._transmit_tape,
            args=(Path(filename).name, data),
            daemon=True,
        )
        self.tape_thread.start()

    def stop_tape(self):
        self.stop_event.set()

    def _transmit_tape(self, name, data):
        sent = 0
        try:
            for offset in range(0, len(data), 16):
                if self.stop_event.is_set() or not self.connected.is_set():
                    break
                chunk = data[offset : offset + 16]
                if not self._send(chunk):
                    break
                sent += len(chunk)
                if self.byte_delay > 0:
                    time.sleep(self.byte_delay * len(chunk))
        finally:
            self.root.after(
                0, self._tape_done, name, sent, len(data), self.stop_event.is_set()
            )

    def _tape_done(self, name, sent, total, stopped):
        if self.closed:
            return
        self.stop_tape_btn.configure(state="disabled")
        if stopped:
            self.status_var.set(f"Tape stopped: {name} ({sent}/{total} B)")
        elif sent == total:
            self.status_var.set(f"Tape sent: {name} ({total} B)")
        else:
            self.status_var.set(f"Tape aborted: {name} ({sent}/{total} B)")

    # ---------- misc ----------

    def clear_output(self):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")

    def save_log(self):
        filename = filedialog.asksaveasfilename(
            title="Save log", defaultextension=".txt",
            filetypes=(("Text", "*.txt"), ("All files", "*")),
        )
        if not filename:
            return
        try:
            Path(filename).write_text(
                self.output.get("1.0", "end"), encoding="utf-8"
            )
        except OSError as e:
            messagebox.showerror("Teletyper", f"Cannot save: {e}")

    def close(self):
        self.closed = True
        self.stop_event.set()
        self.disconnect()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--baud", type=int, default=DEFAULT_BAUD,
        help="Tape pacing in baud (0 = no delay between chunks)",
    )
    parser.add_argument("--legacy-newlines", action="store_true", help="Render CR as newline for legacy emulators")
    args = parser.parse_args()

    root = tk.Tk()
    teletyper = Teletyper(root, args.host, args.port, args.baud)
    teletyper.legacy_newlines = args.legacy_newlines
    root.mainloop()


if __name__ == "__main__":
    main()




# #!/usr/bin/env python3
# """Console for the emulator's raw UART TCP byte bridge (127.0.0.1:8765)."""
# 
# import argparse
# import select
# import socket
# import threading
# import time
# import tkinter as tk
# from pathlib import Path
# from tkinter import filedialog, messagebox, ttk
# 
# HOST = "127.0.0.1"
# PORT = 8765
# 
# 
# class Teletyper:
#     def __init__(self, root: tk.Tk, host: str, port: int) -> None:
#         self.root = root
#         self.host = host
#         self.port = port
#         self.connection: socket.socket | None = None
#         self.connected = threading.Event()
#         self.stop_event = threading.Event()
#         self.window = tk.Frame(root, padx=8, pady=8)
#         self.window.pack(fill="both", expand=True)
#         self.output = tk.Text(self.window, width=80, height=24, wrap="word", state="disabled")
#         self.output.pack(fill="both", expand=True)
#         controls = ttk.Frame(self.window)
#         controls.pack(fill="x", pady=(8, 0))
#         self.status = tk.StringVar(value=f"Disconnected — connect to {host}:{port}")
#         ttk.Label(controls, textvariable=self.status).pack(side="left", expand=True, anchor="w")
#         ttk.Button(controls, text="Connect", command=self.connect).pack(side="left", padx=4)
#         ttk.Button(controls, text="Send raw bytes…", command=self.load_tape).pack(side="left")
#         self.entry = ttk.Entry(self.window)
#         self.entry.pack(fill="x", pady=(8, 0))
#         self.entry.bind("<KeyPress>", self.send_key)
#         self.entry.focus_set()
#         self.root.protocol("WM_DELETE_WINDOW", self.close)
#         self.root.after(50, self.poll_output)
# 
#     def connect(self) -> None:
#         if self.connected.is_set():
#             return
#         try:
#             self.connection = socket.create_connection((self.host, self.port), timeout=2)
#             self.connection.setblocking(True)
#         except OSError as error:
#             messagebox.showerror("Teletyper", f"Cannot connect to emulator UART bridge: {error}")
#             return
#         self.connected.set()
#         self.status.set(f"Connected — emulator UART byte bridge, {self.host}:{self.port}")
# 
#     def _send(self, data: bytes) -> None:
#         connection = self.connection
#         if not self.connected.is_set() or connection is None:
#             return
#         try:
#             connection.sendall(data)
#         except OSError as error:
#             self.status.set(f"Connection lost: {error}")
#             self.connected.clear()
# 
#     def send_key(self, event: tk.Event) -> str | None:
#         if event.keysym in ("Return", "KP_Enter"):
#             self._send(b"\r")
#             return "break"
#         if event.keysym == "BackSpace":
#             self._send(b"\x08")
#             return "break"
#         if event.char and event.char.isprintable():
#             self._send(event.char.encode("ascii", errors="replace"))
#         return None
# 
#     def load_tape(self) -> None:
#         filename = filedialog.askopenfilename(
#             title="Select raw byte stream (sent verbatim)",
#             filetypes=(("All files (sent verbatim)", "*"),),
#         )
#         if not filename:
#             return
#         try:
#             data = Path(filename).read_bytes()
#         except OSError as error:
#             messagebox.showerror("Teletyper", f"Cannot read selected file: {error}")
#             return
#         if not self.connected.is_set():
#             messagebox.showerror("Teletyper", "Connect to the emulator UART bridge before sending bytes.")
#             return
#         threading.Thread(target=self.transmit_tape, args=(data,), daemon=True).start()
#         self.status.set(f"Sending raw bytes: {Path(filename).name} ({len(data)} bytes)")
# 
#     def transmit_tape(self, data: bytes) -> None:
#         # Send file contents verbatim; this is not a paper-tape decoder or loader protocol.
#         for offset in range(0, len(data), 64):
#             if self.stop_event.is_set() or not self.connected.is_set():
#                 break
#             self._send(data[offset : offset + 64])
#             time.sleep(0.01)
#         self.root.after(0, lambda: self.status.set("Tape transmission finished"))
# 
#     def poll_output(self) -> None:
#         connection = self.connection
#         if connection is not None and self.connected.is_set():
#             try:
#                 readable, _, _ = select.select([connection], [], [], 0)
#                 if readable:
#                     data = connection.recv(4096)
#                     if not data:
#                         self.connected.clear()
#                         self.status.set("Disconnected")
#                     else:
#                         self.output.configure(state="normal")
#                         self.output.insert("end", data.decode("ascii", errors="replace"))
#                         self.output.see("end")
#                         self.output.configure(state="disabled")
#             except OSError as error:
#                 self.connected.clear()
#                 self.status.set(f"Connection lost: {error}")
#         self.root.after(50, self.poll_output)
# 
#     def close(self) -> None:
#         self.stop_event.set()
#         if self.connection is not None:
#             self.connection.close()
#         self.root.destroy()
# 
# 
# def main() -> None:
#     parser = argparse.ArgumentParser(description=__doc__)
#     parser.add_argument("--host", default=HOST, help="Altair serial bridge host (default: %(default)s)")
#     parser.add_argument("--port", type=int, default=PORT, help="Altair serial bridge port (default: %(default)s)")
#     args = parser.parse_args()
#     root = tk.Tk()
#     root.title("Altair Teletyper")
#     Teletyper(root, args.host, args.port)
#     root.mainloop()
# 
# 
# if __name__ == "__main__":
#     main()
