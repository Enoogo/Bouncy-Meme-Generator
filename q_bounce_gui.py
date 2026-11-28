import json
import os
import struct
import sys
import sysconfig
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from fractions import Fraction
from io import BytesIO
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageOps, ImageTk


DEFAULT_CONFIG_PATH = Path(__file__).resolve().with_name("q_bounce_config.json")
CONFIG_PATH = (
    Path(sys.executable).with_name(DEFAULT_CONFIG_PATH.name)
    if getattr(sys, "frozen", False)
    else DEFAULT_CONFIG_PATH.with_name("q_bounce_config.local.json")
)
TRANSPARENT = 255
MIN_FRAME_MS = 20


@dataclass(frozen=True)
class Settings:
    base_width_px: int
    pressed_height_percent: float
    pressed_width_ratio: float
    press_ms: int
    release_ms: int
    top_hold_ms: int
    bottom_hold_ms: int
    ease_start_percent: float
    ease_end_percent: float
    transition_frames: int


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    minimum: float
    maximum: float
    step: float


SHAPE = (
    Field("base_width_px", "原高时的宽度（像素）", 16, 4096, 1),
    Field("pressed_height_percent", "压到底的高度（%）", 1, 100, 0.5),
    Field("pressed_width_ratio", "压到底的宽度（倍）", 1, 8, 0.05),
)
TIMING = (
    Field("press_ms", "下压时长（毫秒）", MIN_FRAME_MS, 10000, 10),
    Field("release_ms", "上弹时长（毫秒）", MIN_FRAME_MS, 10000, 10),
    Field("top_hold_ms", "顶部停顿（毫秒）", 0, 10000, 10),
    Field("bottom_hold_ms", "底部停顿（毫秒）", 0, 10000, 10),
)
EASING = (
    Field("ease_start_percent", "起步加速距离（%）", 0, 100, 1),
    Field("ease_end_percent", "到位减速距离（%）", 0, 100, 1),
    Field("transition_frames", "每段最多过渡帧", 1, 120, 1),
)
GROUPS = (("形变", SHAPE), ("节奏", TIMING), ("缓冲和流畅度", EASING))
INTEGER_FIELDS = {"base_width_px", "transition_frames", *(field.key for field in TIMING)}


def parse_settings(values):
    parsed = {}
    for _, group in GROUPS:
        for field in group:
            value = values.get(field.key, "")
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{field.label}需要填写数字。") from None
            if not field.minimum <= number <= field.maximum:
                raise ValueError(f"{field.label}的范围是 {field.minimum:g}–{field.maximum:g}。")
            if field.key in INTEGER_FIELDS:
                if not number.is_integer():
                    raise ValueError(f"{field.label}需要填写整数。")
                number = int(number)
            if field.key.endswith("_ms") and (number % 10 or 0 < number < MIN_FRAME_MS):
                raise ValueError(f"{field.label}请填 10 的倍数，非零时至少为 20。")
            parsed[field.key] = number
    if parsed["ease_start_percent"] + parsed["ease_end_percent"] > 100:
        raise ValueError("起步和到位的缓冲距离相加最多为 100%。")
    return Settings(**parsed)


# This order, baseline and step size are part of the share-code format.
CODE_FIELDS = tuple(asdict(Settings(300, 49, 2, 60, 90, 160, 170, 10, 14, 3)).items())
CODE_STEPS = tuple(map(Fraction, ("1", "0.5", "0.05", "10", "10", "10", "10", "1", "1", "1")))
ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def varint(number):
    result = bytearray()
    while number >= 128:
        result.append(number % 128 + 128)
        number >>= 7
    result.append(number)
    return result


def read_varint(data):
    value = 0
    for shift in range(0, 35, 7):
        byte = next(data)
        value |= (byte & 127) << shift
        if byte < 128:
            return value
    raise ValueError


def signed_code(delta):
    return 2 * abs(int(delta)) - int(delta < 0)


def signed_value(code):
    return -(code // 2 + 1) if code % 2 else code // 2


def base36(number):
    digits = []
    while number:
        number, digit = divmod(number, 36)
        digits.append(ALPHABET[digit])
    return "".join(reversed(digits)) or "0"


def encode_settings(settings):
    payload = bytearray([1])
    single_step = 0
    changes = 0
    small = [0] * len(CODE_FIELDS)
    for i, (key, baseline) in enumerate(CODE_FIELDS):
        value = getattr(settings, key)
        delta = Fraction(str(value)) - baseline
        if not delta:
            continue
        changes += 1
        steps = delta / CODE_STEPS[i]
        small[i] = signed_code(steps) if steps.denominator == 1 else 5
        if steps.denominator == 1:
            payload.extend(varint(i + (signed_code(steps) << 4)))
            if abs(steps) == 1:
                single_step = 1 + 2 * i + int(steps > 0)
        else:
            payload.append(i)
            milli = delta * 1000
            if milli.denominator == 1:
                payload.extend(varint(signed_code(milli)))
            else:
                payload.append(0)
                payload.extend(struct.pack(">d", value))
    if not changes or (changes == 1 and single_step):
        return ALPHABET[single_step]
    sparse = base36(int.from_bytes(payload, "big"))
    if max(small) > 4:
        return sparse
    # Reserve a leading zero for combinations within two steps on every dial.
    radix = 3 if max(small) < 3 else 5
    rank = sum(digit * radix ** i for i, digit in enumerate(small))
    if radix == 5:
        rank += 3 ** len(small)
    return min((sparse, "0" + base36(rank)), key=len)


def decode_settings(text):
    code = text.strip().lower()
    values = dict(CODE_FIELDS)
    try:
        if not 1 <= len(code) <= 128 or any(c not in ALPHABET for c in code):
            raise ValueError
        number = int(code, 36)
        if len(code) > 1 and code[0] == "0":
            limit = 3 ** len(CODE_FIELDS)
            radix = 3 if number < limit else 5
            if radix == 5:
                number -= limit
            for i, (key, baseline) in enumerate(CODE_FIELDS):
                number, digit = divmod(number, radix)
                values[key] = baseline + signed_value(digit) * CODE_STEPS[i]
        elif 0 < number <= 20:
            i = (number - 1) // 2
            key, baseline = CODE_FIELDS[i]
            values[key] = baseline + CODE_STEPS[i] * (1 if number % 2 == 0 else -1)
        elif number:
            data = iter(number.to_bytes((number.bit_length() + 7) // 8, "big"))
            if next(data) != 1:
                raise ValueError
            while True:
                first = next(data, None)
                if first is None:
                    break
                header = first if first < 128 else (first & 127) + (read_varint(data) << 7)
                i, steps = header % 16, header >> 4
                key, baseline = CODE_FIELDS[i]
                if steps:
                    values[key] = baseline + signed_value(steps) * CODE_STEPS[i]
                else:
                    milli = read_varint(data)
                    if milli:
                        values[key] = baseline + Fraction(signed_value(milli), 1000)
                    else:
                        values[key] = struct.unpack(">d", bytes([next(data) for _ in range(8)]))[0]
        settings = parse_settings(values)
        if encode_settings(settings) == code:
            return settings
    except (ValueError, IndexError, StopIteration):
        pass
    raise ValueError("参数码无效，请完整粘贴导出的字母和数字。")


def downloads_folder():
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                path, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
                return Path(os.path.expandvars(path))
        except OSError:
            pass
    return Path.home() / "Downloads"


def load_settings(path=None):
    if path is None:
        path = CONFIG_PATH if CONFIG_PATH.exists() else DEFAULT_CONFIG_PATH
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(values, dict):
        raise ValueError("配置文件需要是 JSON 对象。")
    return parse_settings(values)


def write_atomic(path, write):
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        write(temp_path)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def save_settings(settings, path=CONFIG_PATH):
    content = json.dumps(asdict(settings), ensure_ascii=False, indent=2) + "\n"
    write_atomic(path, lambda temporary: temporary.write_text(content, encoding="utf-8"))


def eased_progress(time, start_distance, end_distance):
    # The cubic portions meet the constant-speed middle with the same slope.
    speed = 1 + 2 * (start_distance + end_distance)
    start_time = 3 * start_distance / speed
    end_time = 3 * end_distance / speed
    if time < start_time:
        return start_distance * (time / start_time) ** 3
    if time > 1 - end_time:
        return 1 - end_distance * ((1 - time) / end_time) ** 3
    return min(1, max(0, start_distance + speed * (time - start_time)))


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    duration_ms: int


def animation_plan(source_size, settings):
    source_width, source_height = source_size
    base_width = settings.base_width_px
    base_height = max(1, round(source_height * base_width / source_width))
    wide_width = round(base_width * settings.pressed_width_ratio)
    low_height = max(1, round(base_height * settings.pressed_height_percent / 100))
    start_distance = settings.ease_start_percent / 100
    end_distance = settings.ease_end_percent / 100
    frames = []
    for descending, duration_ms, hold_ms in (
        (True, settings.press_ms, settings.top_hold_ms),
        (False, settings.release_ms, settings.bottom_hold_ms),
    ):
        if hold_ms:
            size = (base_width, base_height) if descending else (wide_width, low_height)
            frames.append(Frame(*size, hold_ms))
        count = min(settings.transition_frames, duration_ms // MIN_FRAME_MS)
        for index in range(count):
            # Midpoint samples fit between the two held poses. A phase without a
            # hold shows its endpoint in the first motion frame.
            sample = (index + (0.5 if hold_ms else 0)) / count
            progress = eased_progress(sample, start_distance, end_distance)
            if not descending:
                progress = 1 - progress
            width = round(base_width + (wide_width - base_width) * progress)
            height = base_height - round((base_height - low_height) * progress)
            start_ms = round(index * duration_ms / (10 * count)) * 10
            end_ms = round((index + 1) * duration_ms / (10 * count)) * 10
            frames.append(Frame(width, height, end_ms - start_ms))
    return (wide_width, base_height), frames


def load_image(path):
    with Image.open(path) as image:
        source = ImageOps.exif_transpose(image).convert("RGBA")
    if source.getchannel("A").getextrema()[1] < 128:
        raise ValueError("这张图片没有可见内容。")
    return source


def export_gif(source, settings, destination):
    canvas_size, plan = animation_plan(source.size, settings)
    canvas_width, canvas_height = canvas_size
    if max(canvas_size) > 65535 or canvas_width * canvas_height * len(plan) > 180_000_000:
        raise ValueError("动图尺寸过大，请降低输出宽度或过渡帧数。")

    sample = source.copy()
    sample.thumbnail((384, 384), Image.Resampling.LANCZOS)
    palette_source = Image.new("RGB", sample.size)
    palette_source.paste(sample.convert("RGB"), mask=sample.getchannel("A"))
    palette = palette_source.quantize(colors=255)
    colors = palette.getpalette()
    colors = (colors + [0] * 768)[:765] + colors[:3]
    palette.putpalette(colors)
    opaque_indices = list(range(255)) + [0]
    alpha_threshold = [0] * 128 + [255] * 128
    frames = []
    for frame in plan:
        photo = source.resize((frame.width, frame.height), Image.Resampling.LANCZOS)
        visible = photo.getchannel("A").point(alpha_threshold)
        indexed = photo.convert("RGB").quantize(palette=palette, dither=Image.Dither.NONE)
        if indexed.histogram()[TRANSPARENT]:
            indexed = indexed.point(opaque_indices)
        canvas = Image.new("P", canvas_size, TRANSPARENT)
        canvas.putpalette(colors)
        canvas.paste(indexed, ((canvas_width - frame.width) // 2, canvas_height - frame.height), visible)
        frames.append(canvas)

    def save(path):
        frames[0].save(
            path, format="GIF", save_all=True, append_images=frames[1:],
            duration=[frame.duration_ms for frame in plan], loop=0, disposal=2,
            transparency=TRANSPARENT, background=TRANSPARENT, optimize=False,
        )

    write_atomic(destination, save)
    return canvas_size, sum(frame.duration_ms for frame in plan)


def create_window():
    root = tk.Tk()
    try:
        from tkinterdnd2 import DND_FILES, TkinterDnD
    except ImportError:
        return root, None, "拖入图片需要 tkinterdnd2。仍可点击「选择图片」。"

    # Some Windows launchers leave this unset. TkDND needs the architecture of
    # the running Python to select its bundled DLL.
    if os.name == "nt" and not os.environ.get("PROCESSOR_ARCHITECTURE"):
        architecture = {"win32": "x86", "win-amd64": "AMD64", "win-arm64": "ARM64"}
        if sysconfig.get_platform() in architecture:
            os.environ["PROCESSOR_ARCHITECTURE"] = architecture[sysconfig.get_platform()]
    try:
        TkinterDnD.require(root)
    except (AttributeError, RuntimeError, tk.TclError):
        return root, None, "拖放组件无法加载。仍可点击「选择图片」。"
    return root, DND_FILES, ""


@dataclass
class ImageTab:
    path: Path
    data: bytes
    values: dict
    filename: str
    include_code: bool = True
    suffix: str = ""

    def output(self, name, include_code, settings):
        suffix = "_Q_" + encode_settings(settings) if include_code else ""
        name = name.strip()
        stem = name[:-4] if name.lower().endswith(".gif") else name
        stem = stem.removesuffix(self.suffix) or self.path.stem
        return stem + suffix + ".gif", suffix


def settings_text(settings):
    return {key: str(int(value)) if int(value) == value else str(value)
            for key, value in asdict(settings).items()}


def export_batch(jobs, directory):
    errors = []
    for tab_name, data, settings, filename in jobs:
        destination = directory / filename
        stem = destination.stem
        try:
            # Reserve each name exclusively, including against other running instances.
            index = 1
            while True:
                try:
                    destination.touch(exist_ok=False)
                    break
                except FileExistsError:
                    index += 1
                    destination = directory / f"{stem} ({index}).gif"
            try:
                export_gif(load_image(BytesIO(data)), settings, destination)
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        except Exception as error:
            errors.append(f"{tab_name}：{error}")
    return len(jobs) - len(errors), errors


class BounceApp:
    def __init__(self, root, settings, drop_format=None, drop_status=""):
        self.root = root
        root.title("Q 弹 GIF 制作器")
        root.geometry("880x740")
        root.minsize(780, 700)
        self.defaults = settings
        self.tabs = []
        self.active = None
        self.loading = False
        self.source = None
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.export_future = None
        self.refresh_job = self.animation_job = None
        self.photos = []
        self.variables = {}
        self.can_drop = False
        root.protocol("WM_DELETE_WINDOW", self.close)

        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 20, "bold"))
        style.configure("Muted.TLabel", foreground="#544c66")
        style.configure("Export.TButton", background="#5535a1", foreground="white", padding=(14, 8))
        style.map("Export.TButton", background=[("disabled", "#787283"), ("active", "#452780")])

        outer = ttk.Frame(root, padding=20)
        outer.pack(expand=True, fill="both")
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(2, weight=1)
        ttk.Label(outer, text="Q 弹 GIF 制作器", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 14)
        )

        tabs_row = ttk.Frame(outer)
        tabs_row.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.tab_canvas = tk.Canvas(tabs_row, height=1, highlightthickness=0)
        self.tab_canvas.pack(fill="x")
        self.tab_bar = ttk.Frame(self.tab_canvas)
        self.tab_canvas.create_window(0, 0, anchor="nw", window=self.tab_bar)
        self.tab_scroll = ttk.Scrollbar(tabs_row, orient="horizontal", command=self.tab_canvas.xview)
        self.tab_scroll.pack(fill="x")
        self.tab_canvas.configure(xscrollcommand=self.tab_scroll.set)
        self.tab_bar.bind("<Configure>", lambda e: self.tab_canvas.configure(
            height=e.height, scrollregion=self.tab_canvas.bbox("all")))
        self.tab_selection = tk.IntVar(value=-1)

        left = ttk.Frame(outer)
        left.grid(row=2, column=0, sticky="nsew", padx=(0, 16))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)
        pick_row = ttk.Frame(left)
        pick_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(pick_row, text="选择图片…", command=self.choose_image).pack(side="left")
        self.filename = ttk.Label(pick_row, text="未选择图片", style="Muted.TLabel", width=28)
        self.filename.pack(side="left", padx=8)
        self.preview = tk.Canvas(left, background="#f0edf6", highlightthickness=0, width=360, height=450)
        self.preview.grid(row=1, column=0, sticky="nsew")
        self.preview.bind("<Configure>", self.queue_preview)
        self.preview.bind("<Double-Button-1>", lambda event: self.choose_image())
        name_row = ttk.Frame(left)
        name_row.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(name_row, text="输出文件名").pack(side="left", padx=(0, 8))
        self.output_name = tk.StringVar()
        self.output_entry = ttk.Entry(name_row, textvariable=self.output_name)
        self.output_entry.pack(side="left", fill="x", expand=True)
        self.output_entry.state(["disabled"])
        self.output_entry.bind("<Return>", lambda event: self.export())
        self.include_code = tk.BooleanVar(value=True)
        ttk.Checkbutton(left, text="在文件名中包含参数码", variable=self.include_code,
                        command=self.update_filename).grid(row=3, column=0, sticky="w")

        controls = ttk.Frame(outer)
        controls.grid(row=2, column=1, sticky="nsew")
        initial_values = settings_text(settings)
        for label, fields in GROUPS:
            group = ttk.LabelFrame(controls, text=label, padding=(10, 6))
            group.pack(fill="x", pady=(0, 8))
            group.columnconfigure(0, weight=1)
            for row, field in enumerate(fields):
                ttk.Label(group, text=field.label).grid(row=row, column=0, sticky="w", pady=2)
                variable = tk.StringVar(value=initial_values[field.key])
                self.variables[field.key] = variable
                control = ttk.Spinbox(
                    group, from_=field.minimum, to=field.maximum,
                    increment=field.step, textvariable=variable, width=9,
                )
                control.grid(row=row, column=1, padx=(12, 0), pady=2)
                variable.trace_add("write", self.parameters_changed)
        self.timing = ttk.Label(controls, style="Muted.TLabel", wraplength=280)
        self.timing.pack(fill="x", pady=(1, 8))
        config_buttons = ttk.Frame(controls)
        config_buttons.pack(fill="x")
        ttk.Button(config_buttons, text="保存配置", command=self.save_configuration).pack(side="left")
        ttk.Button(config_buttons, text="导出参数", command=self.copy_code).pack(side="left", padx=4)
        ttk.Label(controls, text="导入参数码（粘贴即应用）").pack(anchor="w", pady=(6, 0))
        self.code_input = ttk.Entry(controls)
        self.code_input.pack(fill="x")
        self.code_input.bind("<<Paste>>", self.paste_code)
        self.code_input.bind("<Return>", lambda e: self.apply_code(self.code_input.get()))

        actions = ttk.Frame(outer)
        actions.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        ttk.Label(outer, text="by Enoogo", style="Muted.TLabel").grid(row=4, column=1, sticky="e")
        self.export_button = ttk.Button(
            actions, text="导出 GIF…", command=self.export, style="Export.TButton",
        )
        self.export_button.pack(side="right")
        self.export_button.state(["disabled"])
        self.batch_button = ttk.Button(actions, text="批量导出…", command=self.batch_export)
        self.batch_button.pack(side="right", padx=6)
        self.batch_button.state(["disabled"])
        self.status = ttk.Label(actions, style="Muted.TLabel", wraplength=510)
        self.status.pack(side="left", fill="x", expand=True, padx=(0, 12))
        if drop_format:
            try:
                for target in (self.preview, outer):
                    target.drop_target_register(drop_format)
                    target.dnd_bind("<<Drop>>", self.drop_image)
                self.can_drop = True
            except tk.TclError:
                drop_status = "拖放组件无法注册。仍可点击「选择图片」。"
        if drop_status:
            self.status.configure(text=drop_status)
        self.queue_preview()

    def settings(self):
        return parse_settings(self.field_values())

    def choose_image(self):
        paths = filedialog.askopenfilenames(
            parent=self.root, title="选择图片",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff"), ("所有文件", "*.*")],
        )
        if paths:
            self.open_images(paths)

    def drop_image(self, event):
        paths = self.root.tk.splitlist(event.data)
        self.root.after_idle(self.open_images, paths)
        return "copy"

    def open_images(self, paths):
        errors = []
        start = len(self.tabs)
        for path in map(Path, paths):
            try:
                data = path.read_bytes()
                load_image(BytesIO(data))
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                errors.append(f"{path.name}：{error}")
                continue
            values = (self.field_values() if self.active is None else settings_text(self.defaults))
            index = len(self.tabs)
            self.tabs.append(ImageTab(path, data, values, path.stem + ".gif"))
            ttk.Radiobutton(self.tab_bar, text=path.name, style="Toolbutton",
                            variable=self.tab_selection, value=index,
                            command=lambda i=index: self.select_tab(i)).pack(side="left")
        if len(self.tabs) > start:
            self.select_tab(start)
            self.tab_canvas.update_idletasks()
            button = self.tab_bar.winfo_children()[start]
            self.tab_canvas.xview_moveto(button.winfo_x() / max(1, self.tab_bar.winfo_width()))
        if errors:
            messagebox.showerror("部分图片无法打开", "\n".join(errors), parent=self.root)

    def field_values(self):
        return {key: variable.get() for key, variable in self.variables.items()}

    def remember_tab(self):
        if self.active is not None:
            self.active.values = self.field_values()
            self.active.filename = self.output_name.get()
            self.active.include_code = self.include_code.get()

    def select_tab(self, index):
        self.remember_tab()
        self.loading = True
        self.active = tab = self.tabs[index]
        self.tab_selection.set(index)
        path = tab.path
        self.source = load_image(BytesIO(tab.data))
        self.set_fields(tab.values)
        self.output_name.set(tab.filename)
        self.include_code.set(tab.include_code)
        self.code_input.delete(0, "end")
        self.loading = False
        self.update_filename()
        self.filename.configure(text=path.name)
        self.output_entry.state(["!disabled"])
        self.status.configure(text=f"{path.name} · {self.source.width} × {self.source.height}")
        if self.export_future is None:
            self.export_button.state(["!disabled"])
            self.batch_button.state(["!disabled"])
        if self.animation_job is not None:
            self.root.after_cancel(self.animation_job)
            self.animation_job = None
        self.preview.delete("all")
        self.queue_preview()

    def set_fields(self, values):
        for key, value in values.items():
            self.variables[key].set(value)

    def parameters_changed(self, *_):
        if not self.loading:
            self.update_filename()
            self.queue_preview()

    def update_filename(self):
        if self.active is None:
            return
        try:
            name, suffix = self.active.output(self.output_name.get(), self.include_code.get(), self.settings())
        except ValueError:
            return
        self.output_name.set(name)
        self.active.suffix = suffix

    def copy_code(self):
        try:
            code = encode_settings(self.settings())
            self.root.clipboard_clear()
            self.root.clipboard_append(code)
        except (ValueError, tk.TclError) as error:
            self.status.configure(text=str(error))
            return
        self.status.configure(text=f"参数码已复制 · {code}")

    def paste_code(self, _):
        try:
            code = self.root.clipboard_get().strip()
        except tk.TclError:
            return "break"
        self.code_input.delete(0, "end")
        self.code_input.insert(0, code)
        self.apply_code(code)
        return "break"

    def apply_code(self, code):
        try:
            settings = decode_settings(code)
        except ValueError as error:
            self.status.configure(text=str(error))
            return
        self.loading = True
        self.set_fields(settings_text(settings))
        self.loading = False
        self.parameters_changed()
        self.status.configure(text="已应用全部 10 项参数")

    def queue_preview(self, *_):
        if self.refresh_job is not None:
            self.root.after_cancel(self.refresh_job)
        self.refresh_job = self.root.after(100, self.refresh_preview)

    def refresh_preview(self):
        self.refresh_job = None
        try:
            settings = self.settings()
        except ValueError as error:
            self.timing.configure(text=str(error))
            return
        cycle = settings.press_ms + settings.release_ms + settings.top_hold_ms + settings.bottom_hold_ms
        self.timing.configure(
            text=f"下压速度为上弹的 {settings.release_ms / settings.press_ms:.2f} 倍 · {cycle / 1000:g} 秒/轮"
        )
        if self.animation_job is not None:
            self.root.after_cancel(self.animation_job)
            self.animation_job = None
        self.preview.delete("all")
        width, height = self.preview.winfo_width(), self.preview.winfo_height()
        if self.source is None:
            prompt = "把图片拖到这里" if self.can_drop else "选择一张图片"
            self.preview.create_text(width // 2, height // 2, text=prompt, fill="#4f4264")
            return
        (canvas_width, canvas_height), plan = animation_plan(self.source.size, settings)
        scale = min(max(1, width - 32) / canvas_width, max(1, height - 32) / canvas_height)
        preview_source = self.source.copy()
        preview_source.thumbnail((max(1, width), max(1, height)), Image.Resampling.LANCZOS)
        self.photos = []
        cache = {}
        for frame in plan:
            size = (max(1, round(frame.width * scale)), max(1, round(frame.height * scale)))
            if size not in cache:
                photo = preview_source.resize(size, Image.Resampling.LANCZOS)
                cache[size] = ImageTk.PhotoImage(photo, master=self.root)
            self.photos.append(cache[size])
        bottom = (height + round(canvas_height * scale)) // 2
        self.preview_item = self.preview.create_image(width // 2, bottom, anchor="s")
        self.show_frame(plan, 0)

    def show_frame(self, plan, index):
        self.preview.itemconfigure(self.preview_item, image=self.photos[index])
        self.animation_job = self.root.after(
            plan[index].duration_ms, self.show_frame, plan, (index + 1) % len(plan)
        )

    def save_configuration(self):
        try:
            settings = self.settings()
            save_settings(settings)
            self.defaults = settings
        except (OSError, ValueError) as error:
            messagebox.showerror("未能保存配置", str(error), parent=self.root)
            return
        self.status.configure(text=f"已保存 {CONFIG_PATH.name}")

    def export(self):
        if self.source is None or self.export_future is not None:
            return
        try:
            settings = self.settings()
        except ValueError as error:
            messagebox.showerror("请检查参数", str(error), parent=self.root)
            return
        self.update_filename()
        filename = Path(self.output_name.get()).name
        name = filedialog.asksaveasfilename(
            parent=self.root, title="导出 GIF", defaultextension=".gif",
            filetypes=[("GIF 动图", "*.gif")],
            initialdir=self.export_directory(), initialfile=filename,
        )
        if not name:
            return
        destination = Path(name)
        self.export_button.state(["disabled"])
        self.batch_button.state(["disabled"])
        self.status.configure(text="正在生成 GIF…")
        self.export_future = self.pool.submit(export_gif, self.source, settings, destination)
        self.root.after(50, self.check_export, destination)

    def export_directory(self):
        directory = downloads_folder()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return Path.home()
        return directory

    def batch_export(self):
        if not self.tabs or self.export_future is not None:
            return
        self.remember_tab()
        jobs = []
        for index, tab in enumerate(self.tabs):
            try:
                settings = parse_settings(tab.values)
                filename, _ = tab.output(tab.filename, tab.include_code, settings)
                if (any(c in '<>:"/\\|?*' or ord(c) < 32 for c in filename)
                        or PureWindowsPath(filename).is_reserved()):
                    raise ValueError("文件名含有无效字符或保留名称。")
            except ValueError as error:
                self.select_tab(index)
                messagebox.showerror("请检查标签页", f"{tab.path.name}：{error}", parent=self.root)
                return
            jobs.append((tab.path.name, tab.data, settings, filename))
        directory = filedialog.askdirectory(parent=self.root, title="选择批量导出目录",
                                             initialdir=self.export_directory())
        if not directory:
            return
        self.export_button.state(["disabled"])
        self.batch_button.state(["disabled"])
        self.status.configure(text=f"正在导出 {len(jobs)} 张 GIF…")
        self.export_future = self.pool.submit(export_batch, jobs, Path(directory))
        self.root.after(50, self.check_export, Path(directory), True)

    def check_export(self, destination, batch=False):
        if not self.export_future.done():
            self.root.after(50, self.check_export, destination, batch)
            return
        try:
            result = self.export_future.result()
            if batch:
                count, errors = result
                self.status.configure(text=f"已导出 {count} 张 · 失败 {len(errors)} 张 · {destination}")
                if errors:
                    messagebox.showerror("部分 GIF 未能导出", "\n".join(errors), parent=self.root)
            else:
                (width, height), cycle = result
                self.status.configure(text=f"已导出 {destination.name} · {width} × {height} · {cycle / 1000:g} 秒/轮")
        except Exception as error:
            self.status.configure(text="导出失败")
            messagebox.showerror("未能导出 GIF", str(error), parent=self.root)
        finally:
            self.export_future = None
            self.export_button.state(["!disabled"])
            self.batch_button.state(["!disabled"])

    def close(self):
        self.pool.shutdown(wait=False)
        self.root.destroy()


def main():
    root, drop_format, drop_status = create_window()
    path = CONFIG_PATH if CONFIG_PATH.exists() else DEFAULT_CONFIG_PATH
    try:
        settings = load_settings(path)
    except (OSError, ValueError) as error:
        root.withdraw()
        messagebox.showerror("无法读取配置", f"{path.name}\n{error}", parent=root)
        root.destroy()
        return
    app = BounceApp(root, settings, drop_format, drop_status)
    if len(sys.argv) > 1:
        root.after_idle(app.open_images, sys.argv[1:])
    root.mainloop()


if __name__ == "__main__":
    main()
