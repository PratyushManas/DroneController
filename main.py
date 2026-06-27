"""
=============================================================
 Drone Controller — Android App  (v2)
=============================================================
 Controls:
   - Throttle: vertical slider, 0% to 100%, STAYS where you
     leave it (does not spring back).
   - Yaw: horizontal joystick, springs back to centre.
   - Roll / Pitch: 2-axis joystick, springs back to centre.

 Smoothing:
   Every control axis is low-pass filtered before being sent,
   so rapid finger movement doesn't translate into a choppy
   jump in the UDP packet. This is separate from the network
   send-rate — sending fast with un-smoothed input is what
   caused the choppiness before.

 Packet format (16 bytes, little-endian floats):
   float roll    -30..+30 (deg)
   float pitch   -30..+30 (deg)
   float yaw     -100..+100 (deg/s)
   float thrust  0.0..1.0

 Run on PC:
   pip install kivy
   python main.py
=============================================================
"""

import socket
import struct
import math
from kivy.app import App
from kivy.uix.widget import Widget
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.textinput import TextInput
from kivy.uix.button import Button
from kivy.graphics import Color, Ellipse, Rectangle, Line, RoundedRectangle
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp

# ============================================================
#  Design tokens — cockpit panel theme
# ============================================================
COL_BG        = (0.043, 0.051, 0.059, 1)   # #0B0D0F  near-black panel
COL_PANEL     = (0.071, 0.082, 0.094, 1)   # #121518  raised panel
COL_PANEL_HI  = (0.094, 0.108, 0.125, 1)   # slightly lighter panel
COL_LINE      = (0.165, 0.188, 0.212, 1)   # hairline dividers
COL_AMBER     = (0.961, 0.659, 0.149, 1)   # #F5A826  warning/throttle accent
COL_CYAN      = (0.318, 0.808, 0.886, 1)   # #51CEE2  active/connected accent
COL_GREEN     = (0.357, 0.800, 0.435, 1)   # #5BCC6F  armed/good
COL_RED       = (0.886, 0.298, 0.298, 1)   # #E24C4C  danger/stop
COL_TEXT      = (0.886, 0.902, 0.918, 1)   # #E2E6EA  primary text
COL_TEXT_DIM  = (0.486, 0.529, 0.569, 1)   # #7C8792  secondary text
COL_TICK      = (0.243, 0.275, 0.306, 1)   # tick marks

# ── Default network config ────────────────────────────────────
DEFAULT_ESP32_IP   = "192.168.43.1"
DEFAULT_ESP32_PORT = 5005
TELEMETRY_PORT      = 5006   # ESP32 -> phone, matches firmware's TELEMETRY_PORT

# ── Control ranges ─────────────────────────────────────────────
MAX_ROLL    =  30.0
MAX_PITCH   =  30.0
MAX_YAW     = 100.0
SEND_HZ     =  50     # network send rate
UI_HZ       =  60     # smoothing / redraw rate

# ── Smoothing factor (0–1). Lower = smoother but more lag.
#    0.25 feels responsive but removes jaggedness from touch input.
SMOOTH_ALPHA = 0.25


def lerp(a, b, t):
    return a + (b - a) * t


class ThrottleSlider(Widget):
    """
    Vertical throttle slider. 0.0 (bottom) to 1.0 (top).
    Does NOT spring back — stays wherever released.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.value     = 0.0     # 0.0 to 1.0, persists after release
        self.touch_uid = None
        self.bind(pos=self._redraw, size=self._redraw)

    def _track_rect(self):
        pad_x = self.width * 0.32
        return (self.x + pad_x, self.y + dp(14),
                self.width - 2 * pad_x, self.height - dp(28))

    def _redraw(self, *args):
        self.canvas.clear()
        tx, ty, tw, th = self._track_rect()

        with self.canvas:
            # Outer track
            Color(*COL_PANEL_HI)
            RoundedRectangle(pos=(tx, ty), size=(tw, th), radius=[tw/2])

            # Tick marks every 10%
            Color(*COL_TICK)
            for i in range(0, 11):
                ty_tick = ty + th * (i / 10.0)
                tick_w = tw * 0.6 if i % 5 == 0 else tw * 0.35
                Line(points=[self.x + self.width/2 - tick_w/2, ty_tick,
                             self.x + self.width/2 + tick_w/2, ty_tick], width=1)

            # Filled portion (amber, from bottom up to value)
            fill_h = th * self.value
            Color(*COL_AMBER)
            RoundedRectangle(pos=(tx, ty), size=(tw, max(fill_h, tw)),
                              radius=[tw/2])

            # Handle
            handle_y = ty + fill_h
            handle_r = tw * 0.95
            Color(*COL_PANEL)
            Ellipse(pos=(self.x + self.width/2 - handle_r, handle_y - handle_r),
                    size=(handle_r*2, handle_r*2))
            Color(*COL_AMBER)
            Line(circle=(self.x + self.width/2, handle_y, handle_r), width=dp(2))

    def _update_value(self, ty_touch):
        _, ty, _, th = self._track_rect()
        v = (ty_touch - ty) / th
        self.value = max(0.0, min(1.0, v))
        self._redraw()

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos) and self.touch_uid is None:
            self.touch_uid = touch.uid
            self._update_value(touch.y)
            return True

    def on_touch_move(self, touch):
        if touch.uid == self.touch_uid:
            self._update_value(touch.y)
            return True

    def on_touch_up(self, touch):
        if touch.uid == self.touch_uid:
            self.touch_uid = None
            # Intentionally do NOT reset value — stays in place
            return True


class Joystick(Widget):
    """
    Generic joystick. axes='xy' for full 2-axis, axes='x' for
    horizontal-only (yaw). Always springs back to centre on release.
    """

    def __init__(self, axes='xy', **kwargs):
        super().__init__(**kwargs)
        self.axes      = axes
        self.stick_x   = 0.0
        self.stick_y   = 0.0
        self.touch_uid = None
        self.bind(pos=self._redraw, size=self._redraw)

    @property
    def radius(self):
        return min(self.width, self.height) * 0.46

    @property
    def cx(self):
        return self.x + self.width / 2

    @property
    def cy(self):
        return self.y + self.height / 2

    def _redraw(self, *args):
        self.canvas.clear()
        r = self.radius
        with self.canvas:
            # Outer bezel
            Color(*COL_PANEL_HI)
            Ellipse(pos=(self.cx - r, self.cy - r), size=(r*2, r*2))
            Color(*COL_LINE)
            Line(circle=(self.cx, self.cy, r), width=dp(1.2))

            if self.axes == 'xy':
                # Crosshair + inner guide ring for 2-axis
                Color(*COL_TICK)
                Line(points=[self.cx - r*0.8, self.cy, self.cx + r*0.8, self.cy], width=1)
                Line(points=[self.cx, self.cy - r*0.8, self.cx, self.cy + r*0.8], width=1)
                Line(circle=(self.cx, self.cy, r*0.55), width=1)
            else:
                # Horizontal track for yaw
                Color(*COL_TICK)
                Line(points=[self.cx - r*0.85, self.cy, self.cx + r*0.85, self.cy], width=dp(2))
                for frac in (-0.6, -0.3, 0.3, 0.6):
                    Line(points=[self.cx + frac*r, self.cy - dp(5),
                                 self.cx + frac*r, self.cy + dp(5)], width=1)

            # Stick cap
            dot_r = r * 0.27
            dot_x = self.cx + self.stick_x * (r - dot_r)
            dot_y = self.cy + (self.stick_y * (r - dot_r) if self.axes == 'xy' else 0)

            Color(*COL_PANEL)
            Ellipse(pos=(dot_x - dot_r*1.15, dot_y - dot_r*1.15),
                    size=(dot_r*2.3, dot_r*2.3))
            Color(*COL_CYAN)
            Line(circle=(dot_x, dot_y, dot_r*1.15), width=dp(1.5))
            Ellipse(pos=(dot_x - dot_r, dot_y - dot_r), size=(dot_r*2, dot_r*2))

    def _update_stick(self, tx, ty):
        dx = tx - self.cx
        dy = ty - self.cy if self.axes == 'xy' else 0
        r = self.radius - self.radius * 0.27
        dist = math.hypot(dx, dy)

        if dist > r and dist > 0:
            scale = r / dist
            dx *= scale
            dy *= scale

        self.stick_x = dx / r
        self.stick_y = (dy / r) if self.axes == 'xy' else 0.0
        self._redraw()

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos) and self.touch_uid is None:
            self.touch_uid = touch.uid
            self._update_stick(*touch.pos)
            return True

    def on_touch_move(self, touch):
        if touch.uid == self.touch_uid:
            self._update_stick(*touch.pos)
            return True

    def on_touch_up(self, touch):
        if touch.uid == self.touch_uid:
            self.touch_uid     = None
            self.stick_x        = 0.0
            self.stick_y        = 0.0
            self._redraw()
            return True


class Panel(BoxLayout):
    """A simple raised panel background for grouping controls."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        with self.canvas.before:
            Color(*COL_PANEL)
            self.bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(14)])
            Color(*COL_LINE)
            self.border = Line(rounded_rectangle=(self.x, self.y, self.width, self.height, dp(14)), width=dp(1))
        self.bind(pos=self._update, size=self._update)

    def _update(self, *args):
        self.bg.pos    = self.pos
        self.bg.size   = self.size
        self.border.rounded_rectangle = (self.x, self.y, self.width, self.height, dp(14))


class DroneControllerUI(FloatLayout):

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.sock       = None
        self.telem_sock = None
        self.esp32_ip   = DEFAULT_ESP32_IP
        self.esp32_port = DEFAULT_ESP32_PORT
        self.armed      = False
        self.rx_messages = []

        # Raw (target) values from controls — updated instantly by touch
        self.raw_roll    = 0.0
        self.raw_pitch   = 0.0
        self.raw_yaw     = 0.0
        self.raw_thrust  = 0.0

        # Smoothed (sent) values — chase the raw values gradually
        self.smooth_roll   = 0.0
        self.smooth_pitch  = 0.0
        self.smooth_yaw    = 0.0
        self.smooth_thrust = 0.0

        self._build_ui()

        Clock.schedule_interval(self._update_smoothing, 1.0 / UI_HZ)
        Clock.schedule_interval(self._send_packet, 1.0 / SEND_HZ)
        Clock.schedule_interval(self._update_labels, 1.0 / 15)
        Clock.schedule_interval(self._receive_messages, 0.1)

    # ── UI construction ────────────────────────────────────────

    def _build_ui(self):
        with self.canvas.before:
            Color(*COL_BG)
            self.bg = Rectangle(pos=self.pos, size=self.size)
        self.bind(pos=self._update_bg, size=self._update_bg)

        # ── Top status bar ───────────────────────────────────
        top = Panel(orientation='horizontal', size_hint=(1, None), height=dp(60),
                    pos_hint={'top': 0.995, 'center_x': 0.5},
                    padding=(dp(12), dp(8)), spacing=dp(8))

        self.ip_input = TextInput(
            text=DEFAULT_ESP32_IP, hint_text="ESP32 IP", multiline=False,
            size_hint=(0.36, 1), font_size=dp(15),
            background_color=COL_PANEL_HI, foreground_color=COL_TEXT,
            cursor_color=COL_CYAN, padding=(dp(10), dp(10)))

        self.port_input = TextInput(
            text=str(DEFAULT_ESP32_PORT), hint_text="Port", multiline=False,
            size_hint=(0.16, 1), font_size=dp(15),
            background_color=COL_PANEL_HI, foreground_color=COL_TEXT,
            cursor_color=COL_CYAN, padding=(dp(10), dp(10)))

        self.connect_btn = Button(
            text="CONNECT", size_hint=(0.22, 1), font_size=dp(13), bold=True,
            background_normal='', background_color=COL_PANEL_HI,
            color=COL_CYAN)
        self.connect_btn.bind(on_press=self._on_connect)

        self.arm_btn = Button(
            text="ARM", size_hint=(0.22, 1), font_size=dp(13), bold=True,
            background_normal='', background_color=COL_PANEL_HI,
            color=COL_TEXT_DIM, disabled=True)
        self.arm_btn.bind(on_press=self._on_arm)

        top.add_widget(self.ip_input)
        top.add_widget(self.port_input)
        top.add_widget(self.connect_btn)
        top.add_widget(self.arm_btn)
        self.add_widget(top)

        # ── Status line ───────────────────────────────────────
        self.status_label = Label(
            text="STANDBY", size_hint=(1, None), height=dp(22),
            pos_hint={'top': 0.91, 'center_x': 0.5},
            font_size=dp(12), bold=True, color=COL_TEXT_DIM)
        self.add_widget(self.status_label)

        # ── Throttle slider (far left) ────────────────────────
        slider_panel = Panel(orientation='vertical', size_hint=(None, None),
                             size=(dp(86), dp(300)),
                             pos_hint={'x': 0.025, 'center_y': 0.46})
        self.throttle_slider = ThrottleSlider(size_hint=(1, 1))
        slider_panel.add_widget(self.throttle_slider)
        self.add_widget(slider_panel)

        self.throttle_caption = Label(
            text="THROTTLE", size_hint=(None, None), size=(dp(86), dp(20)),
            pos_hint={'x': 0.025, 'center_y': 0.595},
            font_size=dp(11), bold=True, color=COL_AMBER)
        self.add_widget(self.throttle_caption)

        # ── Yaw joystick (horizontal, bottom-left of centre) ──
        yaw_panel = Panel(size_hint=(None, None), size=(dp(190), dp(110)),
                          pos_hint={'x': 0.20, 'center_y': 0.235})
        self.js_yaw = Joystick(axes='x', size_hint=(1, 1))
        yaw_panel.add_widget(self.js_yaw)
        self.add_widget(yaw_panel)

        self.add_widget(Label(text="ROLL", size_hint=(None, None),
                              size=(dp(190), dp(18)),
                              pos_hint={'x': 0.20, 'center_y': 0.345},
                              font_size=dp(11), bold=True, color=COL_CYAN))

        # ── Roll / Pitch joystick (right side) ────────────────
        rp_panel = Panel(size_hint=(None, None), size=(dp(230), dp(230)),
                         pos_hint={'right': 0.975, 'center_y': 0.46})
        self.js_rp = Joystick(axes='xy', size_hint=(1, 1))
        rp_panel.add_widget(self.js_rp)
        self.add_widget(rp_panel)

        self.add_widget(Label(text="PITCH / ROLL", size_hint=(None, None),
                              size=(dp(230), dp(18)),
                              pos_hint={'right': 0.975, 'center_y': 0.605},
                              font_size=dp(11), bold=True, color=COL_CYAN))

        # ── Telemetry readout (top centre, below status) ─────
        telem_panel = Panel(orientation='vertical', size_hint=(None, None),
                            size=(dp(220), dp(108)),
                            pos_hint={'center_x': 0.5, 'center_y': 0.74},
                            padding=(dp(14), dp(10)), spacing=dp(2))

        self.telem_roll  = Label(text="ROLL    +0.0", font_size=dp(13),
                                 color=COL_TEXT, halign='left', valign='middle')
        self.telem_pitch = Label(text="PITCH   +0.0", font_size=dp(13),
                                 color=COL_TEXT, halign='left', valign='middle')
        self.telem_yaw   = Label(text="YAW     +0.0", font_size=dp(13),
                                 color=COL_TEXT, halign='left', valign='middle')
        self.telem_thr   = Label(text="THROTTLE 0%", font_size=dp(13),
                                 color=COL_AMBER, halign='left', valign='middle', bold=True)

        for lbl in (self.telem_roll, self.telem_pitch, self.telem_yaw, self.telem_thr):
            lbl.bind(size=lambda inst, val: setattr(inst, 'text_size', val))
            telem_panel.add_widget(lbl)

        
        self.add_widget(telem_panel)

        msg_panel = Panel(orientation='vertical', size_hint=(None, None),
                            size=(dp(240), dp(120)),
                            pos_hint={'center_x': 0.5, 'center_y': 0.48})
        self.msg_box = TextInput(readonly=True, multiline=True,
                                 font_size=dp(9),
                                 background_color=COL_PANEL_HI,
                                 foreground_color=COL_TEXT)
        msg_panel.add_widget(self.msg_box)
        self.add_widget(msg_panel)

        export_btn = Button(text='EXPORT LOG', size_hint=(None,None),
                            size=(dp(120), dp(40)),
                            pos_hint={'center_x':0.5,'y':0.14})
        export_btn.bind(on_press=self._export_log)
        self.add_widget(export_btn)


        # ── Emergency stop ─────────────────────────────────────
        estop = Button(text="STOP", size_hint=(None, None), size=(dp(110), dp(48)),
                       pos_hint={'center_x': 0.5, 'y': 0.025},
                       font_size=dp(15), bold=True,
                       background_normal='', background_color=COL_RED,
                       color=(1, 1, 1, 1))
        estop.bind(on_press=self._emergency_stop)
        self.add_widget(estop)

    def _update_bg(self, *args):
        self.bg.pos  = self.pos
        self.bg.size = self.size

    # ── Connection ──────────────────────────────────────────────

    def _on_connect(self, btn):
        try:
            self.esp32_ip   = self.ip_input.text.strip()
            self.esp32_port = int(self.port_input.text.strip())

            if self.sock:
                self.sock.close()
            if self.telem_sock:
                self.telem_sock.close()

            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setblocking(False)

            # Dedicated socket for RECEIVING telemetry from the ESP32.
            # Must be bound to TELEMETRY_PORT so the ESP32 (which sends
            # to a fixed port, not wherever self.sock happens to be) can
            # actually reach us. self.sock above is send-only and gets
            # an OS-assigned ephemeral port, so it can never receive
            # the ESP32's telemetry packets.
            self.telem_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.telem_sock.bind(('0.0.0.0', TELEMETRY_PORT))
            self.telem_sock.setblocking(False)

            self.connect_btn.text  = "LINKED"
            self.connect_btn.color = COL_GREEN
            self.arm_btn.disabled  = False
            self.arm_btn.color     = COL_TEXT
            self.status_label.text  = f"LINKED -> {self.esp32_ip}:{self.esp32_port}"
            self.status_label.color = COL_CYAN

        except Exception as e:
            self.status_label.text  = f"ERROR: {e}"
            self.status_label.color = COL_RED

    def _on_arm(self, btn):
        self.armed = not self.armed
        if self.armed:
            self.arm_btn.text  = "DISARM"
            self.arm_btn.color = COL_RED
            self.status_label.text  = "ARMED - CONTROLS LIVE"
            self.status_label.color = COL_AMBER
        else:
            self.arm_btn.text  = "ARM"
            self.arm_btn.color = COL_TEXT
            self.status_label.text  = "DISARMED"
            self.status_label.color = COL_TEXT_DIM

    def _emergency_stop(self, btn):
        self.armed = False
        self.arm_btn.text  = "ARM"
        self.arm_btn.color = COL_TEXT
        self.throttle_slider.value = 0.0
        self.throttle_slider._redraw()
        self.smooth_thrust = 0.0
        self.raw_thrust    = 0.0
        self._send_zero()
        self.status_label.text  = "EMERGENCY STOP"
        self.status_label.color = COL_RED

    # ── Control value gathering ─────────────────────────────────

    def _gather_raw(self):
        """Read current raw target values from the widgets."""
        self.raw_thrust = self.throttle_slider.value
        self.raw_roll   = self.js_yaw.stick_x * MAX_ROLL
        self.raw_pitch  = -self.js_rp.stick_y * MAX_PITCH
        self.raw_yaw    = self.js_rp.stick_x * MAX_YAW

    def _update_smoothing(self, dt):
        """
        Low-pass filter every axis toward its raw target.
        This is what removes the choppy feeling — instead of
        jumping straight to the touch position, the sent value
        glides toward it each frame.
        """
        self._gather_raw()

        a = SMOOTH_ALPHA
        self.smooth_roll   = lerp(self.smooth_roll,   self.raw_roll,   a)
        self.smooth_pitch  = lerp(self.smooth_pitch,  self.raw_pitch,  a)
        self.smooth_yaw    = lerp(self.smooth_yaw,    self.raw_yaw,    a)
        # Throttle gets lighter smoothing since it's a deliberate
        # absolute position, not a spring-back stick — should feel
        # closer to 1:1 but still de-jittered.
        self.smooth_thrust = lerp(self.smooth_thrust, self.raw_thrust, min(a * 2.0, 1.0))

    # ── Networking ───────────────────────────────────────────────

    def _send_packet(self, dt):
        if not self.sock or not self.armed:
            return
        packet = struct.pack('<ffff', self.smooth_roll, self.smooth_pitch,
                             self.smooth_yaw, self.smooth_thrust)
        try:
            self.sock.sendto(packet, (self.esp32_ip, self.esp32_port))
        except Exception:
            pass

    def _send_zero(self):
        if not self.sock:
            return
        packet = struct.pack('<ffff', 0.0, 0.0, 0.0, 0.0)
        try:
            self.sock.sendto(packet, (self.esp32_ip, self.esp32_port))
        except Exception:
            pass


    def _receive_messages(self, dt):
        if not self.telem_sock:
            return
        try:
            while True:
                data, addr = self.telem_sock.recvfrom(1024)
                msg = data.decode('utf-8', errors='ignore')
                self.rx_messages.append(msg)
                self.rx_messages = self.rx_messages[-500:]
                if hasattr(self, 'msg_box'):
                    self.msg_box.text = "\n".join(self.rx_messages[-20:])
        except BlockingIOError:
            pass
        except Exception:
            pass

    def _export_log(self, btn):
        try:
            with open('esp32_log.txt','w',encoding='utf-8') as f:
                f.write("\n".join(self.rx_messages))
            self.status_label.text = 'LOG SAVED: esp32_log.txt'
        except Exception as e:
            self.status_label.text = f'EXPORT FAILED: {e}'


    # ── Telemetry display ─────────────────────────────────────────

    def _update_labels(self, dt):
        self.telem_roll.text  = f"ROLL     {self.smooth_roll:+5.1f}"
        self.telem_pitch.text = f"PITCH    {self.smooth_pitch:+5.1f}"
        self.telem_yaw.text   = f"YAW      {self.smooth_yaw:+5.1f}"
        self.telem_thr.text   = f"THROTTLE {int(self.smooth_thrust*100):3d}%"


class DroneControllerApp(App):
    def build(self):
        self.title = "Drone Controller"
        Window.clearcolor = COL_BG
        return DroneControllerUI()


if __name__ == "__main__":
    DroneControllerApp().run()
