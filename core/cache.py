"""core/cache.py  -  CORE FILE (do not edit for feature work).

Central in-memory cache (`RAM`). Real-time forwarding reads ONLY from here;
settings changes update RAM first and are persisted to MongoDB asynchronously.
"""
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple


class LRU:
    """Tiny size-bounded dict (keeps RAM flat on 512MB hosts)."""

    def __init__(self, maxsize: int = 30000):
        self.maxsize = maxsize
        self._d: "OrderedDict" = OrderedDict()

    def get(self, key, default=None):
        if key in self._d:
            self._d.move_to_end(key)
            return self._d[key]
        return default

    def set(self, key, value) -> None:
        self._d[key] = value
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize:
            self._d.popitem(last=False)

    def pop(self, key, default=None):
        return self._d.pop(key, default)

    def __contains__(self, key):
        return key in self._d

    def __len__(self):
        return len(self._d)


class _RAM:
    def __init__(self):
        self.users: Dict[int, dict] = {}                 # uid -> user doc
        self.rules: Dict[int, Dict[str, dict]] = {}      # uid -> {rule_id: rule doc}
        self.src_index: Dict[int, Dict[int, List[str]]] = {}  # uid -> {chat_id: [rule_id]}
        self.clients: Dict[int, object] = {}             # uid -> userbot Client
        self.locks: Dict[int, object] = {}               # uid -> asyncio.Lock
        self.last_active: Dict[int, float] = {}
        self.states: Dict[int, dict] = {}                # interactive input states
        self.forwarding: set = set()                     # uids with forwarding ON
        self.dirty: set = set()                          # uids needing DB flush
        self.compiled: Dict[str, dict] = {}              # rule_id -> compiled regex bundle
        self.last_error: Dict[int, str] = {}
        self.stats: Dict[int, dict] = {}
        self.join_ok: Dict[int, float] = {}
        self.album_pending: set = set()
        self.tasks: set = set()
        self.notified: Dict[int, str] = {}               # uid -> date of "limit reached" notice
        self.old_jobs: Dict[int, dict] = {}
        self.backoff: Dict[int, Tuple[int, float]] = {}  # uid -> (attempts, next_try)
        self.msg_map = LRU(30000)                        # (uid,chat,msg,rid) -> [(dest,dmsg)]
        self.by_id = LRU(30000)                          # (uid,msg) -> set(keys)

    # ---------------------------------------------------------------- rules
    def rules_of(self, uid: int) -> Dict[str, dict]:
        return self.rules.setdefault(uid, {})

    def rebuild_index(self, uid: int) -> None:
        idx: Dict[int, List[str]] = {}
        for rid, rule in self.rules_of(uid).items():
            if not rule.get("active", True):
                continue
            for src in rule.get("sources", []):
                idx.setdefault(src["id"], []).append(rid)
        self.src_index[uid] = idx

    def bump(self, uid: int, key: str, n: int = 1) -> None:
        st = self.stats.setdefault(uid, {"sent": 0, "failed": 0, "filtered": 0})
        st[key] = st.get(key, 0) + n

    # ---------------------------------------------------------- message map
    def map_add(self, uid, src_chat, src_msg, rid, dest, dmsg) -> None:
        key = (uid, src_chat, src_msg, rid)
        lst = self.msg_map.get(key)
        if lst is None:
            lst = []
            self.msg_map.set(key, lst)
        if (dest, dmsg) not in lst:
            lst.append((dest, dmsg))
        ids = self.by_id.get((uid, src_msg))
        if ids is None:
            ids = set()
            self.by_id.set((uid, src_msg), ids)
        ids.add(key)

    def map_get(self, uid, src_chat: Optional[int], src_msg: int, rid: Optional[str] = None):
        """Returns [(rule_id, [(dest, dmsg), ...]), ...] found in RAM."""
        out = []
        if src_chat is not None and rid is not None:
            v = self.msg_map.get((uid, src_chat, src_msg, rid))
            return [(rid, list(v))] if v else []
        for key in list(self.by_id.get((uid, src_msg)) or []):
            if src_chat is not None and key[1] != src_chat:
                continue
            if rid is not None and key[3] != rid:
                continue
            v = self.msg_map.get(key)
            if v:
                out.append((key[3], list(v)))
        return out

    def map_drop(self, uid, src_chat, src_msg, rid) -> None:
        self.msg_map.pop((uid, src_chat, src_msg, rid))
        ids = self.by_id.get((uid, src_msg))
        if ids:
            ids.discard((uid, src_chat, src_msg, rid))

    # ---------------------------------------------------------------- load
    async def load(self, database) -> None:
        for u in await database.col("users").find({}).to_list(None):
            self.users[u["_id"]] = u
        for r in await database.col("rules").find({}).to_list(None):
            self.rules_of(r["user_id"])[r["_id"]] = r
        for uid in list(self.users):
            self.rebuild_index(uid)


RAM = _RAM()
