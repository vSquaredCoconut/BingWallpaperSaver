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
from tkinter import filedialog, messagebox, ttk

try:
    from PIL import Image, ImageTk

    HAS_PIL = True
except Exception:  # 没装 Pillow 也能用，只是不显示预览图
    HAS_PIL = False


APP_TITLE = "必应壁纸保存器"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp"}
DATE_PREFIX = re.compile(r"^(\d{8})_")
# 缓存目录里这些子目录放的是缩略图/动画素材，不能当作壁纸
SKIP_DIRS = {"thumbnails", "animassets", "shortcuts"}
DEFAULT_DEST = Path.home() / "Pictures" / "Bing壁纸"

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


class App:
    def __init__(self, root: tk.Tk, auto_run: bool = False):
        self.root = root
        self.cfg = load_config()
        self.src_path = None
        self._photo = None
        self._fitted = False
        self.auto_run = auto_run

        self.mode = tk.StringVar(value=self.cfg.get("mode", "auto"))
        self.path_var = tk.StringVar(value=self.cfg.get("manual_path", ""))
        self.dest_var = tk.StringVar(
            value=self.cfg.get("dest_dir") or str(DEFAULT_DEST)
        )
        self.status_var = tk.StringVar(value="尚未定位壁纸")

        self._build_ui()
        self._sync_mode()
        self.root.after(450, self._fit_window)
        if auto_run:
            self.root.after(150, self._auto_flow)

    def _fit_window(self):
        """内容渲染完成后按真实需求高度收一次窗口，避免底部被任务栏挡住。"""
        if self._fitted:
            return
        self._fitted = True
        self.root.update_idletasks()
        height = min(
            self.root.winfo_reqheight() + 10, self.root.winfo_screenheight() - 80
        )
        self.root.geometry(f"680x{max(height, 560)}")

    # ---------------- 布局

    def _build_ui(self):
        self.root.title(APP_TITLE)
        self.root.geometry("680x700")
        self.root.minsize(620, 600)

        style = ttk.Style()
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 14, "bold"))
        style.configure("Hint.TLabel", foreground="#666666")
        style.configure("Go.TButton", font=("Microsoft YaHei UI", 11, "bold"))

        pad = {"padx": 14}
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text=APP_TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            outer,
            text="从本机必应壁纸缓存中取出当前正在显示的那一张，另存到你的文件夹。",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(2, 12))

        # ① 壁纸来源
        src_box = ttk.LabelFrame(outer, text=" ① 壁纸来源 ", padding=10)
        src_box.pack(fill="x", **pad)

        mode_row = ttk.Frame(src_box)
        mode_row.pack(fill="x")
        ttk.Radiobutton(
            mode_row,
            text="自动寻找地址",
            value="auto",
            variable=self.mode,
            command=self._sync_mode,
        ).pack(side="left")
        ttk.Radiobutton(
            mode_row,
            text="手动输入地址",
            value="manual",
            variable=self.mode,
            command=self._sync_mode,
        ).pack(side="left", padx=(16, 0))
        self.detect_btn = ttk.Button(
            mode_row, text="立即检测", width=10, command=self.do_detect
        )
        self.detect_btn.pack(side="right")

        path_row = ttk.Frame(src_box)
        path_row.pack(fill="x", pady=(8, 0))
        self.path_entry = ttk.Entry(path_row, textvariable=self.path_var)
        self.path_entry.pack(side="left", fill="x", expand=True)
        self.browse_btn = ttk.Button(
            path_row, text="浏览…", width=8, command=self.do_browse_source
        )
        self.browse_btn.pack(side="left", padx=(6, 0))

        ttk.Label(
            src_box,
            text="提示：自动模式读注册表，拿到的就是此刻桌面正在用的那张；"
            "手动模式可填图片路径，也可填缓存目录（如 ...\\LocalState\\images）。",
            style="Hint.TLabel",
            wraplength=590,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))

        info_row = ttk.Frame(src_box)
        info_row.pack(fill="x", pady=(8, 0))
        ttk.Label(info_row, text="状态：").pack(side="left")
        ttk.Label(
            info_row, textvariable=self.status_var, foreground="#1a7f37"
        ).pack(side="left")

        self.preview = ttk.Label(
            src_box, text="（有预览图时显示在这里）", anchor="center", style="Hint.TLabel"
        )
        self.preview.pack(fill="x", pady=(8, 0))

        # ② 保存位置
        dest_box = ttk.LabelFrame(outer, text=" ② 保存位置 ", padding=10)
        dest_box.pack(fill="x", pady=(12, 0), **pad)

        dest_row = ttk.Frame(dest_box)
        dest_row.pack(fill="x")
        self.dest_entry = ttk.Entry(dest_row, textvariable=self.dest_var)
        self.dest_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(
            dest_row, text="选择…", width=8, command=self.do_pick_dest
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            dest_row, text="打开", width=6, command=self.do_open_dest
        ).pack(side="left", padx=(6, 0))

        ttk.Label(
            dest_box,
            text="这个位置会被记住，下次打开直接沿用。保存时保留 Bing 原始文件名。",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(6, 0))

        # ③ 执行
        action = ttk.Frame(outer)
        action.pack(fill="x", pady=(14, 0), **pad)
        ttk.Button(
            action, text="存下今日壁纸", style="Go.TButton", command=self.do_save
        ).pack(side="left")

        footer = ttk.Frame(action)
        footer.pack(side="right")
        ttk.Button(
            footer, text="创建快捷键", width=12, command=self.do_shortcut
        ).pack(side="left")

        # 日志
        log_box = ttk.LabelFrame(outer, text=" 运行记录 ", padding=8)
        log_box.pack(fill="both", expand=True, pady=(12, 0), **pad)
        self.log_text = tk.Text(
            log_box,
            height=4,
            wrap="word",
            relief="flat",
            background="#f6f6f6",
            font=("Microsoft YaHei UI", 9),
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")

        self.log(f"保存位置：{self.dest_var.get()}")
        if self.mode.get() == "auto":
            self.root.after(300, self.do_detect)

    # ---------------- 交互

    def log(self, message: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _sync_mode(self):
        manual = self.mode.get() == "manual"
        self.path_entry.configure(state="normal" if manual else "readonly")
        self.browse_btn.configure(state="normal" if manual else "disabled")
        self.detect_btn.configure(state="disabled" if manual else "normal")
        self.cfg["mode"] = self.mode.get()
        save_config(self.cfg)

    def do_detect(self):
        path, note = detect()
        self.path_var.set(str(path) if path else "")
        self.status_var.set(note)
        if path:
            self.show_preview(path)
            self.log(f"自动定位成功：{path}")
        else:
            self.log("自动定位失败，请切到“手动输入地址”填写路径")

    def do_browse_source(self):
        chosen = filedialog.askopenfilename(
            title="选择壁纸图片",
            filetypes=[("图片文件", "*.jpg *.jpeg *.png *.bmp *.gif *.webp")],
        )
        if chosen:
            self.path_var.set(chosen)
            self.src_path = Path(chosen)
            self.status_var.set("手动指定：图片文件")
            self.show_preview(self.src_path)
            self.cfg["manual_path"] = chosen
            save_config(self.cfg)

    def do_pick_dest(self):
        chosen = filedialog.askdirectory(
            title="选择壁纸保存文件夹", initialdir=self.dest_var.get() or str(Path.home())
        )
        if chosen:
            self.dest_var.set(chosen)
            self.cfg["dest_dir"] = chosen
            save_config(self.cfg)
            self.log(f"保存位置已改为：{chosen}")

    def do_open_dest(self):
        target = Path(self.dest_var.get())
        try:
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(target)  # noqa: S606 - Windows 打开资源管理器
        except Exception as exc:
            self.log(f"打开文件夹失败：{exc}")

    def show_preview(self, path: Path):
        if not HAS_PIL:
            self.preview.configure(text="（未安装 Pillow，已跳过预览）")
            return
        try:
            with Image.open(path) as im:
                im = im.copy()
                im.thumbnail((480, 140))
                self._photo = ImageTk.PhotoImage(im)
            self.preview.configure(image=self._photo, text="")
        except Exception:
            self.preview.configure(image="", text="（预览加载失败）")

    def _resolve_source(self):
        if self.mode.get() == "auto":
            path, note = detect()
            if path:
                self.path_var.set(str(path))
                self.status_var.set(note)
            return path, note
        return resolve_manual(self.path_var.get())

    def do_save(self):
        src, note = self._resolve_source()
        if not src:
            self.status_var.set(note)
            self.log(f"✗ {note}")
            return False
        self.src_path = src
        self.show_preview(src)
        dest = Path(self.dest_var.get().strip() or DEFAULT_DEST)
        try:
            target, state = save_image(src, dest)
        except Exception as exc:
            self.log(f"✗ 保存失败：{exc}")
            messagebox.showerror(APP_TITLE, f"保存失败：\n{exc}")
            return False
        self.status_var.set(note)
        if state == "copied":
            self.log(f"✓ 已保存：{target}")
            self.log(f"  图片信息：{describe(src)}")
        else:
            self.log(f"• 该壁纸此前已保存过，跳过覆盖：{target}")
        self.cfg["dest_dir"] = str(dest)
        save_config(self.cfg)
        return True

    def do_shortcut(self):
        lnk, err = create_shortcut("Ctrl+Alt+B")
        if not lnk:
            self.log(f"✗ 创建快捷键失败：{err}")
            messagebox.showerror(APP_TITLE, f"创建快捷键失败：\n{err}")
            return
        self.log(f"✓ 已在桌面创建快捷方式：{lnk.name}")
        self.log("  按 Ctrl+Alt+B 即可静默保存，结果会自动关闭窗口")
        messagebox.showinfo(
            APP_TITLE,
            "已在桌面创建快捷方式「保存必应壁纸」。\n\n"
            "按 Ctrl+Alt+B 即可随时保存今日壁纸，\n"
            "保存完成后窗口会自动关闭。\n\n"
            "如需换键位：右键该快捷方式 → 属性 → 快捷键 里改。",
        )

    def _auto_flow(self):
        ok = self.do_save()
        if ok:
            self.log("快捷键触发完成，4 秒后自动关闭")
            self.root.after(4000, self.root.destroy)
        else:
            self.log("自动保存未完成，请手动检查路径")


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
