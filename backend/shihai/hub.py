# -*- coding: utf-8 -*-
"""ShihaiHub：轻量多命名空间 / 多用户管理器（延迟决策兼容层）。

用法：
- 单实例模式（默认 flat_default=True）：
    hub = ShihaiHub("./data", flat_default=True)
    mem = hub.get()                 # 直接使用 ./data/memory.db，与单实例完全兼容
- 多用户 / 多产品模式：
    alice = hub.get("user_alice")   # 物理隔离在 ./data/namespaces/user_alice/
    bob = hub.get("user_bob")       # 独立 SQLite / 原文日志 / 快照 / 影子日志
    hub.forget_namespace("user_alice")  # 物理清除单用户全部记忆并清理目录
"""

import os
import re
import shutil
import threading

from .core import ShihaiConfig, ShihaiMemory

_NS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_namespace(namespace):
    """校验命名空间标识，严格防止路径穿越与非法文件名。"""
    if not isinstance(namespace, str):
        raise ValueError("命名空间必须为字符串")
    ns = namespace.strip()
    if not ns or ".." in ns or "/" in ns or "\\" in ns or ":" in ns:
        raise ValueError("非法命名空间：%r" % (namespace,))
    if not _NS_RE.match(ns):
        raise ValueError(
            "命名空间仅允许字母/数字开头，包含 [A-Za-z0-9._-]，长度 1~64：%r"
            % (namespace,)
        )
    return ns


class ShihaiHub:
    """多命名空间记忆容器，支持单实例零迁移平滑演进到多用户物理隔离。"""

    def __init__(self, root_dir, flat_default=True, default_namespace="default",
                 config_factory=None, **default_kwargs):
        self.root_dir = os.path.abspath(str(root_dir))
        self.flat_default = bool(flat_default)
        self.default_namespace = validate_namespace(default_namespace)
        self.config_factory = config_factory
        self._default_kwargs = dict(default_kwargs)
        self._lock = threading.Lock()
        self._instances = {}

    def _ns_dir(self, ns):
        if ns == self.default_namespace and self.flat_default:
            target = self.root_dir
        else:
            target = os.path.join(self.root_dir, "namespaces", ns)
        abs_root = os.path.abspath(self.root_dir)
        abs_target = os.path.abspath(target)
        if abs_target != abs_root:
            try:
                common = os.path.commonpath([abs_root, abs_target])
            except ValueError:
                raise ValueError("命名空间路径越界：%r" % (ns,))
            if common != abs_root:
                raise ValueError("命名空间路径越界：%r" % (ns,))
        return abs_target

    def _normalize(self, namespace):
        if namespace is None or str(namespace).strip() == "":
            return self.default_namespace
        return validate_namespace(str(namespace))

    def get(self, namespace=None):
        """获取指定命名空间的 ShihaiMemory 实例（按需惰性初始化，线程安全）。"""
        ns = self._normalize(namespace)
        with self._lock:
            inst = self._instances.get(ns)
            if inst is not None:
                return inst
            data_dir = self._ns_dir(ns)
            if callable(self.config_factory):
                cfg = self.config_factory(ns, data_dir)
                if isinstance(cfg, ShihaiConfig):
                    if not cfg.data_dir:
                        cfg.data_dir = data_dir
                    inst = ShihaiMemory(cfg)
                else:
                    inst = ShihaiMemory(data_dir, **(cfg or {}))
            else:
                inst = ShihaiMemory(data_dir, **self._default_kwargs)
            self._instances[ns] = inst
            return inst

    def exists(self, namespace):
        ns = self._normalize(namespace)
        with self._lock:
            if ns in self._instances:
                return True
        d = self._ns_dir(ns)
        return os.path.isfile(os.path.join(d, "memory.db"))

    def list_namespaces(self):
        """列出所有已有或已加载的命名空间（升序，default 置前）。"""
        found = set()
        with self._lock:
            found.update(self._instances.keys())
        if self.flat_default and os.path.isfile(
            os.path.join(self.root_dir, "memory.db")
        ):
            found.add(self.default_namespace)
        ns_root = os.path.join(self.root_dir, "namespaces")
        if os.path.isdir(ns_root):
            try:
                for name in os.listdir(ns_root):
                    p = os.path.join(ns_root, name)
                    if os.path.isdir(p):
                        try:
                            found.add(validate_namespace(name))
                        except ValueError:
                            pass
            except OSError:
                pass
        if not found:
            return [self.default_namespace]
        out = sorted(found)
        if self.default_namespace in out:
            out.remove(self.default_namespace)
            out.insert(0, self.default_namespace)
        return out

    def forget_namespace(self, namespace, remove_dir=True):
        """物理清除单个命名空间的全部记忆（不影响其他命名空间）。"""
        ns = self._normalize(namespace)
        with self._lock:
            inst = self._instances.pop(ns, None)
        d = self._ns_dir(ns)
        if inst is None and os.path.isfile(os.path.join(d, "memory.db")):
            inst = ShihaiMemory(d, **self._default_kwargs)
        if inst is not None:
            inst.forget_all()
        if remove_dir and not (ns == self.default_namespace and self.flat_default):
            if os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
        return True
