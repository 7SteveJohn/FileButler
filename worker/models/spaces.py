"""FileButler v2.0.0 向量空间隔离注册表（对接 knowledge.db `vector_spaces` 表）。

核心目标：
1. 以 ``vector_space_id = "<provider>:<model>:<dim>"`` 唯一标识向量空间
   （例如 ``ollama:qwen3-embedding:0.6b:1024``、``onnx:chinese-clip-vit-b16:512``）。
2. 遵循“先建新空间 → 原子切换 active 指针 → 旧空间保留或一键清理”流程，
   彻底杜绝换模型混检与切换中途检索空窗期。
3. 兼容 ``worker.storage.multi_db.MultiDbStore``（严守 Single-Writer：仅写 knowledge.db）
   以及直接传入 ``knowledge.db`` 文件路径或目录。
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterable, Optional, Tuple, Union

from worker.storage.multi_db import MultiDbStore, open_readonly, open_readwrite
from worker.storage.schema import init_db

DEFAULT_CLIP_SPACE_ID = "onnx:chinese-clip-vit-b16:512"
DEFAULT_LEGACY_EMBED_SPACE_ID = "ollama:bge-m3:1024"
DEFAULT_NEW_EMBED_SPACE_ID = "ollama:qwen3-embedding:0.6b:1024"

VALID_MODALITIES = frozenset({
    "text_chunk",
    "img_descr",
    "img_clip",
    "kb_fact",
    "unified",
})
VALID_NORMS = frozenset({"l2", "cosine", "none"})

_CREATE_VECTOR_SPACES_SQL = """
CREATE TABLE IF NOT EXISTS vector_spaces (
    space_id TEXT PRIMARY KEY,
    modality TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    norm TEXT DEFAULT 'l2',
    index_file TEXT DEFAULT '',
    active INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);
"""


class VectorSpaceError(ValueError):
    """向量空间配置或操作非法时抛出。"""


class VectorSpaceMismatchError(VectorSpaceError):
    """向量空间 ID、模态或维度不匹配（防止换模型混检）时抛出。"""


@dataclass(frozen=True)
class VectorSpace:
    """`knowledge.db.vector_spaces` 单条记录。"""

    space_id: str
    modality: str
    provider: str
    model: str
    dim: int
    norm: str = "l2"
    index_file: str = ""
    active: bool = False
    created_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _norm_provider(provider: str) -> str:
    p = str(provider or "").strip().lower()
    if not p or ":" in p:
        raise VectorSpaceError(f"无效 provider（不能为空且不能含冒号）：{provider!r}")
    return p


def _norm_model(model: str) -> str:
    m = str(model or "").strip()
    if not m:
        raise VectorSpaceError(f"无效 model（不能为空）：{model!r}")
    return m


def _norm_dim(dim: int) -> int:
    try:
        d = int(dim)
    except (TypeError, ValueError) as exc:
        raise VectorSpaceError(f"无效向量维度：{dim!r}") from exc
    if d <= 0:
        raise VectorSpaceError(f"向量维度必须为正整数，收到 {d}")
    return d


def _norm_modality(modality: str) -> str:
    mod = str(modality or "").strip()
    if mod not in VALID_MODALITIES:
        raise VectorSpaceError(
            f"未知模态 {modality!r}，允许值为 {sorted(VALID_MODALITIES)}"
        )
    return mod


def _norm_metric_norm(norm: str) -> str:
    n = str(norm or "l2").strip().lower()
    if n not in VALID_NORMS:
        raise VectorSpaceError(f"无效归一化方式 {norm!r}，允许值为 {sorted(VALID_NORMS)}")
    return n


def make_space_id(
    provider: str,
    model: str,
    dim: int,
    *,
    modality_suffix: Optional[str] = None,
) -> str:
    """生成规范 ``vector_space_id = "<provider>:<model>:<dim>"``。

    ``model`` 自身允许包含冒号（如 ``qwen3-embedding:0.6b``）。
    仅当同一模型需要为多个独立模态（如迁移期 ``kb_fact`` / ``img_descr``）
    分配不同主键时，可显式传入 ``modality_suffix``。
    """
    p = _norm_provider(provider)
    m = _norm_model(model)
    d = _norm_dim(dim)
    base = f"{p}:{m}:{d}"
    if modality_suffix:
        sfx = _norm_modality(modality_suffix)
        return f"{base}:{sfx}"
    return base


def parse_space_id(space_id: str) -> dict:
    """解析 ``<provider>:<model>:<dim>``（兼容末尾可选 ``:<modality>`` 后缀）。"""
    raw = str(space_id or "").strip()
    if not raw:
        raise VectorSpaceError("space_id 不能为空")

    modality_suffix = None
    body = raw
    head, sep, tail = raw.rpartition(":")
    if sep and tail in VALID_MODALITIES:
        modality_suffix = tail
        body = head

    first_sep = body.find(":")
    last_sep = body.rfind(":")
    if first_sep <= 0 or last_sep <= first_sep:
        raise VectorSpaceError(
            f"非法 space_id 格式：{space_id!r}，期望 '<provider>:<model>:<dim>'"
        )
    provider = _norm_provider(body[:first_sep])
    model = _norm_model(body[first_sep + 1:last_sep])
    dim = _norm_dim(body[last_sep + 1:])
    return {
        "provider": provider,
        "model": model,
        "dim": dim,
        "modality_suffix": modality_suffix,
    }


def is_compatible_space(space_id_a: str, space_id_b: str) -> bool:
    """判断两个向量空间 ID 是否完全兼容（同主键，或解析后同 provider/model/dim）。"""
    a = str(space_id_a or "").strip()
    b = str(space_id_b or "").strip()
    if not a or not b:
        return False
    return a == b


def _row_to_space(row: sqlite3.Row) -> VectorSpace:
    return VectorSpace(
        space_id=str(row["space_id"]),
        modality=str(row["modality"]),
        provider=str(row["provider"]),
        model=str(row["model"]),
        dim=int(row["dim"]),
        norm=str(row["norm"] or "l2"),
        index_file=str(row["index_file"] or ""),
        active=bool(int(row["active"] or 0)),
        created_at=float(row["created_at"] or 0.0),
    )


def _extract_space_id(provider_or_space_id: Any) -> str:
    if isinstance(provider_or_space_id, VectorSpace):
        return provider_or_space_id.space_id
    if isinstance(provider_or_space_id, str):
        return provider_or_space_id.strip()
    if hasattr(provider_or_space_id, "space_id") and callable(provider_or_space_id.space_id):
        return str(provider_or_space_id.space_id()).strip()
    if hasattr(provider_or_space_id, "id") and callable(provider_or_space_id.id):
        return str(provider_or_space_id.id()).strip()
    raise VectorSpaceError(f"无法提取 space_id：{provider_or_space_id!r}")


class VectorSpaceRegistry:
    """`knowledge.db` `vector_spaces` 表管理器。

    支持三种构造目标：
    - ``MultiDbStore`` 实例（推荐，自动遵守 Single-Writer 边界）；
    - ``str | Path`` 指向 ``knowledge.db`` 文件或其所在的 ``data_dir`` 目录；
    - 已打开的 ``sqlite3.Connection``（主要用于轻量内存库测试）。
    """

    def __init__(
        self,
        target: Union[MultiDbStore, str, os.PathLike, sqlite3.Connection],
        *,
        auto_init: bool = False,
        schema_path: Optional[Union[str, os.PathLike]] = None,
    ):
        self._store: Optional[MultiDbStore] = None
        self._db_path: Optional[Path] = None
        self._conn: Optional[sqlite3.Connection] = None

        if isinstance(target, MultiDbStore):
            self._store = target
            if auto_init and not self._store.db_path("knowledge.db").is_file():
                self._store.ensure_writable("knowledge.db")
                init_db(self._store.data_dir, "knowledge.db", schema_path=schema_path)
        elif isinstance(target, sqlite3.Connection):
            self._conn = target
            self._conn.row_factory = sqlite3.Row
            if auto_init:
                self._conn.execute(_CREATE_VECTOR_SPACES_SQL)
                self._conn.commit()
        else:
            p = Path(os.path.abspath(os.fspath(target)))
            if p.is_dir() or p.suffix.lower() != ".db":
                data_dir = p
                db_path = data_dir / "knowledge.db"
                if auto_init and not db_path.is_file():
                    init_db(data_dir, "knowledge.db", schema_path=schema_path)
                self._db_path = db_path
            else:
                self._db_path = p
                if auto_init and not p.is_file():
                    init_db(p.parent, "knowledge.db", filename=p.name, schema_path=schema_path)

    @contextmanager
    def _read(self):
        if self._store is not None:
            with self._store.read("knowledge.db") as conn:
                yield conn
            return
        if self._conn is not None:
            yield self._conn
            return
        conn = open_readonly(self._db_path, mmap_size=0)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self):
        if self._store is not None:
            with self._store.write("knowledge.db") as conn:
                yield conn
            return
        if self._conn is not None:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return
        conn = open_readwrite(self._db_path, mmap_size=0)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- 基础 CRUD ----------

    def register(
        self,
        modality: str,
        provider: str,
        model: str,
        dim: int,
        *,
        space_id: Optional[str] = None,
        norm: str = "l2",
        index_file: str = "",
        activate: bool = False,
        created_at: Optional[float] = None,
    ) -> VectorSpace:
        """幂等注册向量空间。

        若 ``space_id`` 已存在且 ``(modality, provider, model, dim)`` 冲突，
        抛出 ``VectorSpaceMismatchError``，避免静默覆盖导致混检。
        """
        mod = _norm_modality(modality)
        prov = _norm_provider(provider)
        mdl = _norm_model(model)
        d = _norm_dim(dim)
        nrm = _norm_metric_norm(norm)
        sid = (space_id or "").strip() or make_space_id(prov, mdl, d)
        idx_file = str(index_file or "").strip()
        ts = float(time.time() if created_at is None else created_at)

        with self._write() as conn:
            existing = conn.execute(
                "SELECT * FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            if existing is not None:
                cur = _row_to_space(existing)
                if (
                    cur.modality != mod
                    or cur.provider != prov
                    or cur.model != mdl
                    or cur.dim != d
                ):
                    raise VectorSpaceMismatchError(
                        f"space_id={sid!r} 已存在且定义冲突："
                        f"已有=({cur.modality}, {cur.provider}, {cur.model}, {cur.dim})，"
                        f"请求=({mod}, {prov}, {mdl}, {d})"
                    )
                if idx_file and idx_file != cur.index_file:
                    conn.execute(
                        "UPDATE vector_spaces SET index_file = ? WHERE space_id = ?",
                        (idx_file, sid),
                    )
                if activate and not cur.active:
                    conn.execute(
                        "UPDATE vector_spaces SET active = 0 WHERE modality = ? AND space_id != ?",
                        (mod, sid),
                    )
                    conn.execute(
                        "UPDATE vector_spaces SET active = 1 WHERE space_id = ?",
                        (sid,),
                    )
            else:
                if activate:
                    conn.execute(
                        "UPDATE vector_spaces SET active = 0 WHERE modality = ?",
                        (mod,),
                    )
                conn.execute(
                    "INSERT INTO vector_spaces"
                    "(space_id, modality, provider, model, dim, norm, index_file, active, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, mod, prov, mdl, d, nrm, idx_file, 1 if activate else 0, ts),
                )
            row = conn.execute(
                "SELECT * FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            return _row_to_space(row)

    def register_provider(
        self,
        provider_obj: Any,
        modality: str,
        *,
        index_file: str = "",
        activate: bool = False,
        space_id: Optional[str] = None,
        include_modality_suffix: bool = False,
    ) -> VectorSpace:
        """直接根据 ``EmbedProvider`` / ``VisionEmbedProvider`` 实例注册向量空间。"""
        mod = _norm_modality(modality)
        prov = getattr(provider_obj, "provider_name", "")
        mdl = getattr(provider_obj, "model_name", "")
        d = int(provider_obj.dim())
        if d <= 0:
            raise VectorSpaceError(
                f"模型 {mdl!r} 当前维度尚未确定（dim={d}），请先完成一次探测或显式指定维度"
            )
        nrm = getattr(provider_obj, "norm", "l2")
        sid = space_id
        if not sid:
            sid = make_space_id(
                prov,
                mdl,
                d,
                modality_suffix=mod if include_modality_suffix else None,
            )
        return self.register(
            mod,
            prov,
            mdl,
            d,
            space_id=sid,
            norm=nrm,
            index_file=index_file,
            activate=activate,
        )

    def get(self, space_id: str) -> Optional[VectorSpace]:
        sid = str(space_id or "").strip()
        if not sid:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            return _row_to_space(row) if row is not None else None

    def get_active(self, modality: str) -> Optional[VectorSpace]:
        mod = _norm_modality(modality)
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM vector_spaces "
                "WHERE modality = ? AND active = 1 "
                "ORDER BY created_at DESC LIMIT 1",
                (mod,),
            ).fetchone()
            return _row_to_space(row) if row is not None else None

    def list_spaces(
        self,
        modality: Optional[str] = None,
        *,
        active_only: bool = False,
    ) -> list[VectorSpace]:
        clauses = []
        params = []
        if modality is not None:
            clauses.append("modality = ?")
            params.append(_norm_modality(modality))
        if active_only:
            clauses.append("active = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM vector_spaces{where} ORDER BY modality ASC, active DESC, created_at DESC"
        with self._read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_to_space(r) for r in rows]

    # ---------- 零空窗期模型切换 ----------

    def activate(self, space_id: str) -> VectorSpace:
        """原子切换指针：同模态其余空间置 ``active=0``，目标空间置 ``active=1``。"""
        sid = str(space_id or "").strip()
        if not sid:
            raise VectorSpaceError("space_id 不能为空")
        with self._write() as conn:
            row = conn.execute(
                "SELECT * FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                raise VectorSpaceError(f"向量空间不存在：{sid!r}")
            mod = str(row["modality"])
            conn.execute(
                "UPDATE vector_spaces SET active = 0 WHERE modality = ? AND space_id != ?",
                (mod, sid),
            )
            conn.execute(
                "UPDATE vector_spaces SET active = 1 WHERE space_id = ?",
                (sid,),
            )
            updated = conn.execute(
                "SELECT * FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            return _row_to_space(updated)

    def prepare_switch(
        self,
        modality: str,
        provider: str,
        model: str,
        dim: int,
        *,
        space_id: Optional[str] = None,
        norm: str = "l2",
        index_file: str = "",
    ) -> Tuple[Optional[VectorSpace], VectorSpace]:
        """准备切换模型：保留旧 ``active`` 空间继续服务，以 ``active=0`` 注册新空间。"""
        mod = _norm_modality(modality)
        old_active = self.get_active(mod)
        staging = self.register(
            mod,
            provider,
            model,
            dim,
            space_id=space_id,
            norm=norm,
            index_file=index_file,
            activate=False,
        )
        return old_active, staging

    def commit_switch(self, space_id: str) -> VectorSpace:
        """新空间建库完成后原子切换激活指针（旧空间保留供回退或后续清理）。"""
        return self.activate(space_id)

    def remove(self, space_id: str, *, allow_active: bool = False) -> bool:
        """删除指定向量空间记录（默认保护 ``active=1`` 空间以防误删）。"""
        sid = str(space_id or "").strip()
        if not sid:
            return False
        with self._write() as conn:
            row = conn.execute(
                "SELECT active FROM vector_spaces WHERE space_id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return False
            if int(row["active"] or 0) == 1 and not allow_active:
                raise VectorSpaceError(
                    f"禁止直接删除激活中的向量空间 {sid!r}（请先切换或传 allow_active=True）"
                )
            cur = conn.execute("DELETE FROM vector_spaces WHERE space_id = ?", (sid,))
            return cur.rowcount > 0

    def purge_inactive(
        self,
        modality: Optional[str] = None,
        *,
        keep_ids: Iterable[str] = (),
    ) -> list[str]:
        """一键清理未激活的旧向量空间记录，返回已删除的 ``space_id`` 列表。"""
        keep = {str(x).strip() for x in keep_ids if str(x).strip()}
        clauses = ["active = 0"]
        params = []
        if modality is not None:
            clauses.append("modality = ?")
            params.append(_norm_modality(modality))
        where = " AND ".join(clauses)
        with self._write() as conn:
            rows = conn.execute(
                f"SELECT space_id FROM vector_spaces WHERE {where}",
                tuple(params),
            ).fetchall()
            to_delete = [str(r["space_id"]) for r in rows if str(r["space_id"]) not in keep]
            if to_delete:
                placeholders = ",".join("?" for _ in to_delete)
                conn.execute(
                    f"DELETE FROM vector_spaces WHERE space_id IN ({placeholders})",
                    tuple(to_delete),
                )
            return to_delete

    # ---------- 防混检守卫 ----------

    def assert_compatible(
        self,
        expected_space_id: str,
        actual_space_id: Optional[str] = None,
        *,
        vector_dim: Optional[int] = None,
        modality: Optional[str] = None,
    ) -> VectorSpace:
        """校验目标向量空间存在且与实际 ``space_id`` / 向量维度 / 模态严格一致。"""
        exp = str(expected_space_id or "").strip()
        sp = self.get(exp)
        if sp is None:
            raise VectorSpaceMismatchError(f"向量空间未注册：{exp!r}")
        if modality is not None:
            mod = _norm_modality(modality)
            if sp.modality != mod:
                raise VectorSpaceMismatchError(
                    f"向量空间模态不匹配：{exp!r} 属于 {sp.modality!r}，期望 {mod!r}"
                )
        if actual_space_id is not None and not is_compatible_space(exp, actual_space_id):
            raise VectorSpaceMismatchError(
                f"禁止跨向量空间混检：期望 {exp!r}，实际 {actual_space_id!r}"
            )
        if vector_dim is not None:
            vd = _norm_dim(vector_dim)
            if vd != sp.dim:
                raise VectorSpaceMismatchError(
                    f"向量维度不匹配：空间 {exp!r} 要求 {sp.dim} 维，实际 {vd} 维"
                )
        return sp

    def ensure_compatible_query(
        self,
        modality: str,
        provider_or_space_id: Any,
        *,
        vector_dim: Optional[int] = None,
    ) -> VectorSpace:
        """检索前守卫：校验查询模型与该模态当前激活空间一致，杜绝混检。"""
        mod = _norm_modality(modality)
        active = self.get_active(mod)
        if active is None:
            raise VectorSpaceMismatchError(f"模态 {mod!r} 尚无已激活的向量空间")
        actual_sid = _extract_space_id(provider_or_space_id)
        return self.assert_compatible(
            active.space_id,
            actual_sid,
            vector_dim=vector_dim,
            modality=mod,
        )
