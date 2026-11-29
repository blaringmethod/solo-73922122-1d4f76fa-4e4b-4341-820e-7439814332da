"""配音交付包：按受理时的同一份帧条快照打 ZIP，可选已发的包作底版。

规则：
- 清单（ZIP 内 manifest.txt）写明底版包号，并按顺序列出每一帧 PNG 的
  SHA-256；同一张图在帧条里出现几次就列几次。
- 选了底版：底版清单里已有的图不再装包，其余 PNG 以 <sha256>.png 命名，
  相同内容只放一份；不选底版则带齐全部用图。
- 帧序与图片取自受理时（同一个 BEGIN IMMEDIATE 事务内）的帧条快照，
  打包期间其他窗口照常剪辑；任何一步失败都整体回滚，
  只有打包成功的包才落库并列在镜头页。
- ZIP 整体存 SQLite：之后镜头再改或服务重启，
  按包号重下的清单和 PNG 都与发出时逐字节相同。
"""
import hashlib
import io
import zipfile

from flask import Blueprint
from flask import abort
from flask import current_app
from flask import flash
from flask import redirect
from flask import request
from flask import url_for

from .db import get_db
from .db import immediate_transaction

bp = Blueprint("packages", __name__)

MANIFEST_NAME = "manifest.txt"
# ZIP 条目统一固定时间戳：同一份快照重打包得到逐字节相同的内容
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def parse_manifest_hashes(manifest_text):
    """取出清单“帧序”段里按顺序列出的 SHA-256（每行一个）。"""
    lines = manifest_text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("帧序"):
            return [ln.strip() for ln in lines[i + 1:] if ln.strip()]
    raise ValueError("清单缺少帧序段")


def read_manifest_hashes(zip_bytes):
    """从已发出的包 ZIP 里读回帧序 SHA-256 列表。"""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        return parse_manifest_hashes(zf.read(MANIFEST_NAME).decode("utf-8"))


def build_manifest(package_id, shot, base_id, created_at, hashes, image_count):
    """清单文本：先头部字段，再“帧序”段逐行列 SHA-256。"""
    shot_name = " ".join(str(shot["name"]).split())  # 名称里的换行压成空格，保住行结构
    base_label = str(base_id) if base_id is not None else "无（整包）"
    header = [
        "配音交付包清单",
        f"包号: {package_id}",
        f"镜头: #{shot['id']} {shot_name}",
        f"底版包号: {base_label}",
        f"生成时间: {created_at}",
        f"帧数: {len(hashes)}",
        f"随包图片: {image_count}",
        "帧序（每行一帧 PNG 的 SHA-256，同一张图出现几次列几次）:",
    ]
    return "\n".join(header + hashes) + "\n"


def build_zip(manifest_text, images):
    """images: [(sha256, png_bytes), ...]，已去重，按帧序中首次出现的次序排列。

    PNG 本身已压缩，ZIP 用 STORED 直存：快，且内容确定。
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        info = zipfile.ZipInfo(MANIFEST_NAME, ZIP_TIMESTAMP)
        info.compress_type = zipfile.ZIP_STORED
        zf.writestr(info, manifest_text.encode("utf-8"))
        for digest, data in images:
            entry = zipfile.ZipInfo(f"{digest}.png", ZIP_TIMESTAMP)
            entry.compress_type = zipfile.ZIP_STORED
            zf.writestr(entry, data)
    return buf.getvalue()


@bp.route("/shots/<int:shot_id>/packages", methods=["POST"])
def create_package(shot_id):
    """受理打包：在同一事务里取帧条快照、判底版、生成 ZIP 并落库。"""
    base_raw = (request.form.get("base_package_id") or "").strip()
    db = get_db()
    with immediate_transaction(db) as tx:
        shot = tx.execute("SELECT * FROM shot WHERE id=?", (shot_id,)).fetchone()
        if shot is None:
            abort(404)
        # 快照：本事务内读到的帧序与图片即“受理时的同一份帧条”
        frames = tx.execute(
            "SELECT position, sha256, content FROM frame WHERE shot_id=? "
            "ORDER BY position, id",
            (shot_id,),
        ).fetchall()
        if not frames:
            flash("帧条为空，没有可打包的帧。", "error")
            return redirect(url_for("shots.shot_detail", shot_id=shot_id))

        base_id = None
        base_hashes = set()
        if base_raw:
            try:
                base_id = int(base_raw)
            except ValueError:
                flash("底版包号无效。", "error")
                return redirect(url_for("shots.shot_detail", shot_id=shot_id))
            base = tx.execute(
                "SELECT * FROM delivery_package WHERE id=?", (base_id,)
            ).fetchone()
            if base is None:
                flash(
                    f"底版包 #{base_id} 不存在（只有打包成功的包才能作底版）。",
                    "error",
                )
                return redirect(url_for("shots.shot_detail", shot_id=shot_id))
            if base["shot_id"] != shot_id:
                flash(
                    f"底版包 #{base_id} 属于镜头 #{base['shot_id']}，"
                    "不能作本镜头的底版。",
                    "error",
                )
                return redirect(url_for("shots.shot_detail", shot_id=shot_id))
            base_hashes = set(read_manifest_hashes(base["zip_blob"]))

        hashes = [f["sha256"] for f in frames]
        # 底版清单已有的图不装包；其余按 sha256 去重，相同内容只放一份
        images = []
        seen = set()
        for f in frames:
            digest = f["sha256"]
            if digest in base_hashes or digest in seen:
                continue
            seen.add(digest)
            images.append((digest, f["content"]))

        cur = tx.execute(
            "INSERT INTO delivery_package"
            "(shot_id, base_package_id, frame_count, image_count, zip_blob, zip_sha256) "
            "VALUES(?,?,?,?,?,?)",
            (shot_id, base_id, len(frames), len(images), b"", ""),
        )
        package_id = cur.lastrowid
        created_at = tx.execute(
            "SELECT created_at FROM delivery_package WHERE id=?", (package_id,)
        ).fetchone()["created_at"]
        manifest = build_manifest(
            package_id, shot, base_id, created_at, hashes, len(images)
        )
        zip_bytes = build_zip(manifest, images)
        tx.execute(
            "UPDATE delivery_package SET zip_blob=?, zip_sha256=? WHERE id=?",
            (zip_bytes, hashlib.sha256(zip_bytes).hexdigest(), package_id),
        )
    if base_id is None:
        flash(
            f"交付包 #{package_id} 已生成（整包：{len(frames)} 帧，"
            f"随包图片 {len(images)} 张）。"
        )
    else:
        flash(
            f"交付包 #{package_id} 已生成（底版 #{base_id}：{len(frames)} 帧，"
            f"新图 {len(images)} 张）。"
        )
    return redirect(url_for("shots.shot_detail", shot_id=shot_id))


@bp.route("/packages/<int:package_id>/download")
def download_package(package_id):
    """按包号重下：直接发还落库的 ZIP，与发出时逐字节相同。"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM delivery_package WHERE id=?", (package_id,)
    ).fetchone()
    if row is None:
        abort(404)
    return current_app.response_class(
        row["zip_blob"],
        mimetype="application/zip",
        headers={
            "Content-Disposition": "attachment; "
            f'filename="shot-{row["shot_id"]}-package-{package_id}.zip"',
            "Cache-Control": "no-store",
        },
    )
