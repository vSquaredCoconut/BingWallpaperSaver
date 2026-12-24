# -*- coding: utf-8 -*-
"""必应壁纸保存器 —— 把本机必应壁纸应用正在显示的今日壁纸保存成图片文件。

背景：微软的必应壁纸（Bing Wallpaper）桌面版没有提供“另存为/导出”功能，
它只把每天的 4K 原图缓存在本机，收藏夹里的图也无法直接导出到文件夹。
本工具通过两层定位找到这张缓存图，再复制到你指定的目录。

定位顺序：
1. 读取注册表 HKCU\\Control Panel\\Desktop\\WallPaper —— 这是 Windows
   当前正在使用的壁纸文件绝对路径，最准确；
2. 注册表不可用时，扫描必应壁纸的缓存目录，按文件名前缀的日期
   (YYYYMMDD_) 取最新的一张。

界面：两步式。先填缓存地址与保存位置并确认，之后只剩一个保存按钮。

许可：MIT
"""

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox

try:
    from PIL import Image

    HAS_PIL = True
except Exception:  # 没装 Pillow 也能用，只是取不到分辨率信息
    HAS_PIL = False


APP_TITLE = "必应壁纸保存器"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp"}
DATE_PREFIX = re.compile(r"^(\d{8})_")
# 缓存目录里这些子目录放的是缩略图/动画素材，不能当作壁纸
SKIP_DIRS = {"thumbnails", "animassets", "shortcuts"}
DEFAULT_DEST = Path.home() / "Pictures" / "Bing壁纸"

# 界面用的极简视觉变量：白底、单一强调色、无阴影
BG = "#FFFFFF"
FG = "#1A1A1A"
MUTED = "#6E6E6E"
ACCENT = "#0F6CBD"
ACCENT_HOVER = "#0B5394"
BORDER = "#D0D0D0"

F_TITLE = ("Microsoft YaHei UI", 13, "bold")
F_BODY = ("Microsoft YaHei UI", 9)
F_LABEL = ("Microsoft YaHei UI", 8)
F_BTN = ("Microsoft YaHei UI", 13, "bold")
F_LINK = ("Microsoft YaHei UI", 8)

_config_path = None


# ---------------------------------------------------------------- 基础路径


def app_dir() -> Path:
    """程序所在目录（打包后是 exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def local_appdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))


def config_file() -> Path:
    """配置文件优先放在程序目录（绿色版习惯），不可写时退回 %APPDATA%。"""
    global _config_path
    if _config_path is not None:
        return _config_path
    candidate = app_dir() / "config.json"
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        with open(candidate, "a", encoding="utf-8"):
            pass
        _config_path = candidate
    except OSError:
        fallback = Path(os.environ.get("APPDATA") or Path.home()) / "BingWallpaperSaver"
        fallback.mkdir(parents=True, exist_ok=True)
        _config_path = fallback / "config.json"
    return _config_path


def load_config() -> dict:
    try:
        return json.loads(config_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    try:
        config_file().write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


# ---------------------------------------------------------------- 壁纸定位


def registry_wallpaper():
    """读取注册表里“当前正在显示的壁纸”路径，只在它确实位于必应目录内时才采信。"""
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as key:
            value = winreg.QueryValueEx(key, "WallPaper")[0]
    except OSError:
        return None
    if not value:
        return None
    path = Path(value)
    # Windows 有时会写转码缓存文件，只有必应壁纸目录下的路径才是原图
    if "bingwallpaper" not in str(path).lower():
        return None
    if not path.is_file() or path.suffix.lower() not in IMAGE_EXTS:
        return None
    return path


def cache_roots():
    """返回本机所有可能的必应壁纸缓存目录。"""
    roots = []
    packages = local_appdata() / "Packages"
    if packages.is_dir():
        for pkg in sorted(packages.glob("Microsoft.BingWallpaper_*")):
            images = pkg / "LocalState" / "images"
            if images.is_dir():
                roots.append(images)
    # 旧版（非商店版）必应壁纸的缓存位置
    legacy = local_appdata() / "Microsoft" / "BingWallpaperApp" / "WPImages"
    if legacy.is_dir():
        roots.append(legacy)
    return roots


def image_date(path: Path) -> dt.date:
    """壁纸日期：优先解析文件名前缀 YYYYMMDD_，解析不到才用修改时间。

    不能直接用修改时间——同一天批量下载的多张图 mtime 会完全相同，
    排序结果不可靠。
    """
    m = DATE_PREFIX.match(path.name)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%Y%m%d").date()
        except ValueError:
            pass
    return dt.date.fromtimestamp(path.stat().st_mtime)


def iter_images(root: Path):
    """递归列出 root 下的壁纸图片，跳过缩略图和过小的文件。"""
    for p in root.rglob("*"):
        try:
            if not p.is_file() or p.suffix.lower() not in IMAGE_EXTS:
                continue
            if {q.lower() for q in p.parts} & SKIP_DIRS:
                continue
            if p.stat().st_size < 50 * 1024:
                continue
        except OSError:
            continue
        yield p


def latest_in(root: Path):
    best, best_key = None, None
    for p in iter_images(root):
        try:
            key = (image_date(p), p.stat().st_mtime)
        except OSError:
            continue
        if best is None or key > best_key:
            best, best_key = p, key
    return best


def detect():
    """自动定位今日壁纸，返回 (路径, 来源说明)。"""
    reg = registry_wallpaper()
    if reg:
        return reg, "注册表：当前正在显示的壁纸"
    for root in cache_roots():
        found = latest_in(root)
        if found:
            return found, f"缓存目录：{root}"
    return None, "未找到，请手动指定"


def resolve_manual(text: str):
    """手动输入既可以是图片文件，也可以是缓存目录（目录则取其中最新一张）。"""
    text = (text or "").strip().strip('"')
    if not text:
        return None, "请先填写壁纸路径"
    path = Path(text)
    if path.is_file():
        if path.suffix.lower() in IMAGE_EXTS:
            return path, "手动指定：图片文件"
        return None, "该文件不是图片"
    if path.is_dir():
        found = latest_in(path)
        if found:
            return found, "手动指定：目录内最新图片"
        return None, "该目录下没有找到图片"
    return None, "路径不存在"


# ---------------------------------------------------------------- 保存


def file_digest(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def save_image(src: Path, dest_dir: Path):
    """把壁纸复制到目标目录，保留原始文件名。返回 (目标路径, 状态)。

    状态：copied 已复制 / exists 已存在且内容相同
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / src.name
    if target.exists():
        if file_digest(target) == file_digest(src):
            return target, "exists"
        i = 1
        while True:
            candidate = dest_dir / f"{src.stem}_{i}{src.suffix}"
            if not candidate.exists():
                target = candidate
                break
            i += 1
    shutil.copy2(src, target)
    return target, "copied"


def short_name(name: str, limit: int = 30) -> str:
    """文件名太长时中间截断，避免状态行折成三行。"""
    if len(name) <= limit:
        return name
    keep = limit - 1
    head = (keep + 1) // 2
    tail = keep - head
    return f"{name[:head]}…{name[-tail:]}"


def describe(path: Path) -> str:
    parts = [f"{image_date(path):%Y-%m-%d}"]
    if HAS_PIL:
        try:
            with Image.open(path) as im:
                parts.append(f"{im.width}×{im.height}")
        except Exception:
            pass
    try:
        parts.append(f"{path.stat().st_size / 1024:,.0f} KB")
    except OSError:
        pass
    return " · ".join(parts)


# ---------------------------------------------------------------- 桌面快捷方式


def desktop_dir() -> Path:
    """桌面目录。可能被 OneDrive 重定向，所以要读注册表而不能写死路径。"""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value = winreg.QueryValueEx(key, "Desktop")[0]
        path = Path(os.path.expandvars(value))
        if path.is_dir():
            return path
    except OSError:
        pass
    return Path.home() / "Desktop"


def create_shortcut(hotkey: str = "Ctrl+Alt+B"):
    """在桌面创建带全局快捷键的快捷方式，返回 (lnk 路径, 错误信息)。"""
    if getattr(sys, "frozen", False):
        target = Path(sys.executable)
        arguments = "--auto"
        workdir = target.parent
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        target = pyw if pyw.exists() else Path(sys.executable)
        arguments = f'"{Path(__file__).resolve()}" --auto'
        workdir = Path(__file__).resolve().parent

    def quote(p):
        return str(p).replace("'", "''")

    desktop = desktop_dir()
    lnk_path = desktop / "保存必应壁纸.lnk"
    script = f"""$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$lnk='{quote(lnk_path)}'
$ws=New-Object -ComObject WScript.Shell
$s=$ws.CreateShortcut($lnk)
$s.TargetPath='{quote(target)}'
$s.Arguments='{arguments}'
$s.WorkingDirectory='{quote(workdir)}'
$s.Description='保存今日必应壁纸'
$s.Hotkey='{hotkey}'
$s.Save()
"""
    temp = Path(os.environ.get("TEMP", app_dir())) / "bws_shortcut.ps1"
    try:
        # 带 BOM 保存，Windows PowerShell 才能正确读取中文
        temp.write_text(script, encoding="utf-8-sig")
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(temp),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        return None, f"调用 PowerShell 失败：{exc}"
    finally:
        try:
            temp.unlink()
        except OSError:
            pass

    if proc.returncode != 0 or not lnk_path.exists():
        detail = (proc.stderr or "创建失败").strip().splitlines()
        return None, detail[0] if detail else "创建失败"
    return lnk_path, ""


# ---------------------------------------------------------------- 界面


def link_button(parent, text, command):
    """极简文字链，用于“设置”“创建快捷键”这类次要入口。"""
    lbl = tk.Label(
        parent,
        text=text,
        bg=BG,
        fg=MUTED,
        font=F_LINK,
        cursor="hand2",
    )
    lbl.bind("<Button-1>", lambda _e: command())
    lbl.bind("<Enter>", lambda _e: lbl.configure(fg=ACCENT))
    lbl.bind("<Leave>", lambda _e: lbl.configure(fg=MUTED))
    return lbl


def ghost_button(parent, text, command, width=6):
    """次级按钮：白底细边，不抢主按钮的视觉重量。"""
    return tk.Button(
        parent,
        text=text,
        command=command,
        width=width,
        bg=BG,
        fg=FG,
        activebackground="#F2F2F2",
        activeforeground=FG,
        font=F_BODY,
        relief="solid",
        bd=1,
        cursor="hand2",
    )


class App:
    def __init__(self, root: tk.Tk, auto_run: bool = False):
        self.root = root
        self.cfg = load_config()
        self.mode = tk.StringVar(value=self.cfg.get("mode", "auto"))
        self.path_var = tk.StringVar(value=self.cfg.get("manual_path", ""))
        self.dest_var = tk.StringVar(
            value=self.cfg.get("dest_dir") or str(DEFAULT_DEST)
        )
        self.status_var = tk.StringVar(value="")

        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)

        self.setup_page = self._build_setup()
        self.ready_page = self._build_ready()

        if auto_run:
            # 快捷键触发的启动方式：直接存，窗口留着让用户看结果
            self._show_ready()
            self.root.after(120, self.do_save)
        elif self.cfg.get("ready") and (
            self.mode.get() == "manual" or registry_or_cache_available()
        ):
            self._show_ready()
            if self.mode.get() == "auto":
                self.root.after(120, self._silent_check)
        else:
            self._show_setup()
            if self.mode.get() == "auto":
                self.root.after(120, self._detect_fill)

    # ---------------- 第一步：填写与确认

    def _build_setup(self) -> tk.Frame:
        page = tk.Frame(self.root, bg=BG, padx=22, pady=18)

        tk.Label(
            page, text="填好地址，确认后只留一个保存按钮", bg=BG, fg=MUTED, font=F_LABEL
        ).pack(anchor="w", pady=(0, 14))

        tk.Label(page, text="壁纸缓存地址", bg=BG, fg=FG, font=F_BODY).pack(anchor="w")
        row1 = tk.Frame(page, bg=BG)
        row1.pack(fill="x", pady=(4, 14))
        self.path_entry = tk.Entry(
            row1,
            textvariable=self.path_var,
            font=F_BODY,
            bg=BG,
            fg=FG,
            relief="solid",
            bd=1,
            highlightthickness=0,
            insertbackground=FG,
        )
        self.path_entry.pack(side="left", fill="x", expand=True, ipady=4)
        ghost_button(row1, "浏览", self._browse_src).pack(side="left", padx=(8, 0))

        tk.Label(page, text="保存位置", bg=BG, fg=FG, font=F_BODY).pack(anchor="w")
        row2 = tk.Frame(page, bg=BG)
        row2.pack(fill="x", pady=(4, 0))
        self.dest_entry = tk.Entry(
            row2,
            textvariable=self.dest_var,
            font=F_BODY,
            bg=BG,
            fg=FG,
            relief="solid",
            bd=1,
            highlightthickness=0,
            insertbackground=FG,
        )
        self.dest_entry.pack(side="left", fill="x", expand=True, ipady=4)
        ghost_button(row2, "选择", self._pick_dest).pack(side="left", padx=(8, 0))

        bottom = tk.Frame(page, bg=BG)
        bottom.pack(fill="x", pady=(18, 0))
        link_button(bottom, "创建桌面快捷键", self._shortcut).pack(side="left")

        self.confirm_btn = tk.Button(
            bottom,
            text="确定",
            command=self._confirm,
            bg=ACCENT,
            fg="#FFFFFF",
            activebackground=ACCENT_HOVER,
            activeforeground="#FFFFFF",
            font=F_BODY,
            relief="flat",
            bd=0,
            padx=22,
            pady=6,
            cursor="hand2",
        )
        self.confirm_btn.pack(side="right")
        return page

    def _browse_src(self):
        chosen = filedialog.askopenfilename(
            title="选择壁纸图片或缓存目录",
            filetypes=[("图片文件", "*.jpg *.jpeg *.png *.bmp *.gif *.webp")],
        )
        if chosen:
            self.path_var.set(chosen)
            self.mode.set("manual")

    def _pick_dest(self):
        chosen = filedialog.askdirectory(
            title="选择保存位置", initialdir=self.dest_var.get() or str(Path.home())
        )
        if chosen:
            self.dest_var.set(chosen)

    def _detect_fill(self):
        """自动模式下把检测结果填进输入框，用户可见可改。"""
        src, _ = detect()
        if src:
            self.path_var.set(str(src))
            self.mode.set("auto")

    def _confirm(self):
        src, note = self._current_source()
        if not src:
            messagebox.showwarning(APP_TITLE, f"{note}\n\n请检查壁纸缓存地址。")
            return
        dest_text = self.dest_var.get().strip()
        if not dest_text:
            messagebox.showwarning(APP_TITLE, "请先选择保存位置。")
            return
        try:
            Path(dest_text).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"保存位置不可用：\n{exc}")
            return

        self.cfg["ready"] = True
        self.cfg["mode"] = self.mode.get()
        self.cfg["manual_path"] = (
            self.path_var.get().strip() if self.mode.get() == "manual" else ""
        )
        self.cfg["dest_dir"] = dest_text
        save_config(self.cfg)
        self._show_ready()
        self.status_var.set("已就绪")

    # ---------------- 第二步：只剩一个按钮

    def _build_ready(self) -> tk.Frame:
        page = tk.Frame(self.root, bg=BG, padx=24, pady=22)

        self.save_btn = tk.Button(
            page,
            text="保存壁纸",
            command=self.do_save,
            bg=ACCENT,
            fg="#FFFFFF",
            activebackground=ACCENT_HOVER,
            activeforeground="#FFFFFF",
            font=F_BTN,
            relief="flat",
            bd=0,
            pady=13,
            cursor="hand2",
        )
        self.save_btn.pack(fill="x")

        tk.Label(
            page,
            textvariable=self.status_var,
            bg=BG,
            fg=MUTED,
            font=F_BODY,
            wraplength=290,
            justify="center",
        ).pack(pady=(11, 0))

        bottom = tk.Frame(page, bg=BG)
        bottom.pack(fill="x", pady=(10, 0))
        link_button(bottom, "设置", self._back_to_setup).pack(side="left")
        return page

    # ---------------- 页面切换

    def _center(self, width: int, height: int):
        self.root.update_idletasks()
        x = (self.root.winfo_screenwidth() - width) // 2
        y = (self.root.winfo_screenheight() - height) // 2 - 40
        self.root.geometry(f"{width}x{height}+{max(x, 0)}+{max(y, 0)}")

    def _show_setup(self):
        self.ready_page.pack_forget()
        self.setup_page.pack(fill="both", expand=True)
        self._center(560, 264)

    def _show_ready(self):
        self.setup_page.pack_forget()
        self.ready_page.pack(fill="both", expand=True)
        self._center(342, 180)

    def _back_to_setup(self):
        self.cfg["ready"] = False
        save_config(self.cfg)
        self.status_var.set("")
        self._show_setup()
        if self.mode.get() == "auto":
            self._detect_fill()

    # ---------------- 核心动作

    def _current_source(self):
        if self.mode.get() == "manual":
            return resolve_manual(self.path_var.get())
        return detect()

    def _silent_check(self):
        src, note = detect()
        if src:
            self.status_var.set(f"今日：{image_date(src):%m月%d日}")
        else:
            self.status_var.set(note)

    def do_save(self):
        src, note = self._current_source()
        if not src:
            self.status_var.set(f"✗ {note}")
            return False
        dest = Path(self.dest_var.get().strip() or DEFAULT_DEST)
        try:
            target, state = save_image(src, dest)
        except Exception as exc:
            self.status_var.set(f"✗ 保存失败：{exc}")
            return False
        if state == "copied":
            self.status_var.set(f"✓ 已保存 {short_name(target.name)}")
        else:
            self.status_var.set("• 这张已经存过了")
        return True

    def _shortcut(self):
        lnk, err = create_shortcut("Ctrl+Alt+B")
        if not lnk:
            messagebox.showerror(APP_TITLE, f"创建快捷键失败：\n{err}")
            return
        messagebox.showinfo(
            APP_TITLE,
            "桌面已生成「保存必应壁纸」。\n\n"
            "按 Ctrl+Alt+B 直接保存，窗口会留在原地。\n"
            "要换键位：右键该快捷方式 → 属性 → 快捷键。",
        )


def registry_or_cache_available() -> bool:
    """开机时判断本机是否还找得到必应壁纸，找不到就退回设置页。"""
    return registry_wallpaper() is not None or bool(cache_roots())


def main():
    auto = "--auto" in sys.argv
    try:  # 高 DPI 下界面不糊
        from ctypes import windll

        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root, auto_run=auto)
    root.mainloop()


if __name__ == "__main__":
    main()
