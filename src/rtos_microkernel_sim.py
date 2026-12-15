"""Deterministic QNX Neutrino 8.0 Microkernel Pulse & Priority-Inheritance Simulator.

Models tick-accurate deterministic real-time scheduling across 256 priority levels
(0..255), QNX Neutrino fixed-size pulse IPC channels (ChannelCreate, ConnectAttach,
MsgSendPulse, MsgReceivePulse), transitive PTHREAD_PRIO_INHERIT priority elevation,
wait-for graph deadlock detection, priority-inversion latency quantification, and
QNX Adaptive Partitioning Scheduler (APS) guaranteed CPU budget enforcement.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Deque, Dict, List, Optional, Sequence, Set, Tuple


PRIORITY_LEVELS = 256
MIN_PRIORITY = 0
MAX_PRIORITY = 255
DEFAULT_WINDOW_TICKS = 100
DEFAULT_DEADLINE_US = 500.0


class PulseCode(Enum):
    """QNX Neutrino fixed pulse event codes (_PULSE_CODE_MINAVAIL + offset)."""

    HEARTBEAT = 1
    SAFE_HALT = 2
    TORQUE_OVERLOAD = 3
    INFUSION_BOLUS_TRIP = 4
    OCCLUSION_TRIP = 5
    DEADLOCK_ABORT = 6
    SHUTDOWN = 7


class ThreadState(Enum):
    """Lifecycle states of a scheduled QNX microkernel thread."""

    READY = "READY"
    RUNNING = "RUNNING"
    BLOCKED_MUTEX = "BLOCKED_MUTEX"
    BLOCKED_RECEIVE = "BLOCKED_RECEIVE"
    SLEEPING = "SLEEPING"
    TERMINATED = "TERMINATED"


class DeadlockDetectedError(RuntimeError):
    """Raised when wait-for graph cycle detection locates a circular mutex wait."""

    def __init__(self, cycle_tids: List[int], mutex_ids: List[int]) -> None:
        self.cycle_tids = list(cycle_tids)
        self.mutex_ids = list(mutex_ids)
        chain = " -> ".join(f"T{tid}" for tid in cycle_tids)
        super().__init__(f"Circular mutex deadlock detected: {chain} (mutexes={mutex_ids})")


@dataclass(frozen=True)
class QnxPulse:
    """Fixed-size 16-byte QNX Neutrino pulse message structure."""

    code: int
    value: int
    priority: int
    scoid: int
    timestamp_tick: int


@dataclass
class QnxChannel:
    """Kernel pulse channel created via ChannelCreate(_NTO_CHF_PRIVATE)."""

    chid: int
    flags: int
    owner_tid: int
    max_queue_depth: int = 256
    queue: Deque[QnxPulse] = field(default_factory=deque)
    pulses_enqueued: int = 0
    pulses_received: int = 0
    overflow_drops: int = 0
    waiting_receivers: Deque[int] = field(default_factory=deque)

    def enqueue_pulse(self, pulse: QnxPulse) -> bool:
        """Insert pulse in strict priority-ordered ring buffer without heap growth."""
        if len(self.queue) >= self.max_queue_depth:
            self.overflow_drops += 1
            return False
        ordered = list(self.queue)
        inserted = False
        for idx, existing in enumerate(ordered):
            if pulse.priority > existing.priority:
                ordered.insert(idx, pulse)
                inserted = True
                break
        if not inserted:
            ordered.append(pulse)
        self.queue = deque(ordered)
        self.pulses_enqueued += 1
        return True

    def pop_pulse(self) -> Optional[QnxPulse]:
        """Dequeue highest-priority pending pulse if available."""
        if not self.queue:
            return None
        pulse = self.queue.popleft()
        self.pulses_received += 1
        return pulse


@dataclass
class QnxConnection:
    """Client connection handle returned by ConnectAttach."""

    coid: int
    nd: int
    pid: int
    chid: int
    index: int
    flags: int
    detached: bool = False


@dataclass
class PriorityInheritanceMutex:
    """Mutex supporting PTHREAD_PRIO_INHERIT transitive priority elevation."""

    mutex_id: int
    name: str
    prio_inherit_enabled: bool = True
    owner_tid: Optional[int] = None
    recursion_count: int = 0
    waiters: List[int] = field(default_factory=list)
    elevation_events: int = 0
    max_inherited_priority: int = 0
    total_contended_ticks: int = 0


@dataclass
class AdaptivePartition:
    """QNX Adaptive Partitioning Scheduler (APS) budget configuration & tracking."""

    partition_id: int
    name: str
    budget_percent: float
    critical_budget_ticks: int = 0
    ticks_consumed_window: int = 0
    total_ticks_consumed: int = 0
    window_history: Deque[int] = field(default_factory=deque)
    throttled_ticks: int = 0

    def record_tick(self, active: bool, window_size: int) -> None:
        val = 1 if active else 0
        self.window_history.append(val)
        self.ticks_consumed_window += val
        self.total_ticks_consumed += val
        while len(self.window_history) > window_size:
            dropped = self.window_history.popleft()
            self.ticks_consumed_window -= dropped

    def utilization_ratio(self, window_size: int) -> float:
        denom = max(1, min(window_size, len(self.window_history)))
        return self.ticks_consumed_window / float(denom)

    def has_guaranteed_budget(self, window_size: int) -> bool:
        allowed_ticks = (self.budget_percent / 100.0) * float(window_size)
        return float(self.ticks_consumed_window) < allowed_ticks


@dataclass
class KernelThread:
    """Scheduled real-time thread running within an APS partition."""

    tid: int
    name: str
    base_priority: int
    partition_id: int
    period_ticks: int
    wcet_ticks: int
    deadline_ticks: int
    effective_priority: int = 0
    state: ThreadState = ThreadState.READY
    blocked_on_mutex: Optional[int] = None
    blocked_on_channel: Optional[int] = None
    held_mutexes: List[int] = field(default_factory=list)
    remaining_work_ticks: int = 0
    next_release_tick: int = 0
    current_activation_tick: int = 0
    preemptions: int = 0
    completions: int = 0
    deadline_misses: int = 0
    max_response_ticks: int = 0
    last_response_ticks: int = 0
    inversion_ticks_suffered: int = 0
    inherited_boosts_received: int = 0

    def __post_init__(self) -> None:
        if not (MIN_PRIORITY <= self.base_priority <= MAX_PRIORITY):
            raise ValueError(f"Priority {self.base_priority} out of QNX range [0, {MAX_PRIORITY}]")
        self.effective_priority = self.base_priority


@dataclass
class InversionIncident:
    """Recorded priority inversion window observed during simulation."""

    start_tick: int
    end_tick: int
    duration_ticks: int
    high_tid: int
    medium_tid: int
    low_owner_tid: int
    mutex_id: int
    mitigated_by_pi: bool


@dataclass
class DeadlockIncident:
    """Recorded circular wait event flagged by the wait-for graph detector."""

    tick: int
    cycle_tids: List[int]
    mutex_ids: List[int]
    resolved: bool


@dataclass
class SimulationSummary:
    """Comprehensive execution telemetry emitted by QnxMicrokernelSimulator."""

    total_ticks: int
    tick_duration_us: float
    prio_inherit_enabled: bool
    aps_enforced: bool
    priority_levels: int
    pulses_sent: int
    pulses_received: int
    pulse_drop_count: int
    deadline_misses: int
    max_response_us: float
    p95_response_us: float
    p99_response_us: float
    inversion_incidents: List[InversionIncident]
    total_inversion_us: float
    deadlocks_detected: List[DeadlockIncident]
    aps_partition_utilization: Dict[str, float]
    thread_metrics: Dict[str, Dict[str, float]]
    elevation_count: int

    def to_dict(self) -> Dict[str, object]:
        return {
            "total_ticks": self.total_ticks,
            "tick_duration_us": self.tick_duration_us,
            "prio_inherit_enabled": self.prio_inherit_enabled,
            "aps_enforced": self.aps_enforced,
            "priority_levels": self.priority_levels,
            "pulses_sent": self.pulses_sent,
            "pulses_received": self.pulses_received,
            "pulse_drop_count": self.pulse_drop_count,
            "deadline_misses": self.deadline_misses,
            "max_response_us": round(self.max_response_us, 3),
            "p95_response_us": round(self.p95_response_us, 3),
            "p99_response_us": round(self.p99_response_us, 3),
            "inversion_incident_count": len(self.inversion_incidents),
            "total_inversion_us": round(self.total_inversion_us, 3),
            "deadlocks_detected": [
                {
                    "tick": d.tick,
                    "cycle_tids": d.cycle_tids,
                    "mutex_ids": d.mutex_ids,
                    "resolved": d.resolved,
                }
                for d in self.deadlocks_detected
            ],
            "aps_partition_utilization": {
                k: round(v, 4) for k, v in self.aps_partition_utilization.items()
            },
            "thread_metrics": self.thread_metrics,
            "elevation_count": self.elevation_count,
        }


class QnxMicrokernelSimulator:
    """Tick-accurate QNX Neutrino 8.0 scheduler, pulse IPC & PI mutex kernel model."""

    def __init__(
        self,
        tick_duration_us: float = 10.0,
        aps_window_ticks: int = DEFAULT_WINDOW_TICKS,
        prio_inherit_enabled: bool = True,
        aps_enforced: bool = True,
    ) -> None:
        if tick_duration_us <= 0.0:
            raise ValueError("tick_duration_us must be positive")
        self.tick_duration_us = float(tick_duration_us)
        self.aps_window_ticks = int(aps_window_ticks)
        self.prio_inherit_enabled = bool(prio_inherit_enabled)
        self.aps_enforced = bool(aps_enforced)

        self.current_tick = 0
        self._next_chid = 1
        self._next_coid = 100
        self._next_mutex_id = 1
        self._next_tid = 1
        self._next_partition_id = 1

        self.channels: Dict[int, QnxChannel] = {}
        self.connections: Dict[int, QnxConnection] = {}
        self.mutexes: Dict[int, PriorityInheritanceMutex] = {}
        self.partitions: Dict[int, AdaptivePartition] = {}
        self.threads: Dict[int, KernelThread] = {}
        self.priority_ready_queues: List[Deque[int]] = [deque() for _ in range(PRIORITY_LEVELS)]

        self.active_tid: Optional[int] = None
        self.response_samples_ticks: List[int] = []
        self.inversion_incidents: List[InversionIncident] = []
        self.deadlock_incidents: List[DeadlockIncident] = []
        self.pulse_trace: List[QnxPulse] = []
        self._open_inversion_by_tid: Dict[int, Dict[str, int]] = {}

        self.create_partition("safety_critical", budget_percent=65.0)

    def create_partition(self, name: str, budget_percent: float) -> AdaptivePartition:
        """Create an APS scheduling partition with a validated CPU budget percentage."""
        if budget_percent <= 0.0 or budget_percent > 100.0:
            raise ValueError("budget_percent must be within (0, 100]")
        total_existing = sum(p.budget_percent for p in self.partitions.values())
        if name == "safety_critical" and 0 in [0] and len(self.partitions) == 0:
            pass
        elif total_existing + budget_percent > 100.0001:
            raise ValueError(
                f"Total APS budget cannot exceed 100% (existing={total_existing:.1f}%, add={budget_percent:.1f}%)"
            )
        pid = self._next_partition_id
        self._next_partition_id += 1
        part = AdaptivePartition(partition_id=pid, name=name, budget_percent=float(budget_percent))
        self.partitions[pid] = part
        return part

    def reset_partitions(self, specs: Sequence[Tuple[str, float]]) -> Dict[str, AdaptivePartition]:
        """Replace APS partitions atomically with explicit (name, budget_pct) specs."""
        total = sum(b for _, b in specs)
        if abs(total - 100.0) > 1e-3 and total > 100.0:
            raise ValueError(f"Partition sum {total:.2f}% exceeds 100%")
        self.partitions.clear()
        self._next_partition_id = 1
        out: Dict[str, AdaptivePartition] = {}
        for name, budget in specs:
            part = self.create_partition(name, budget)
            out[name] = part
        return out

    def create_thread(
        self,
        name: str,
        priority: int,
        partition_name: str = "safety_critical",
        period_ticks: int = 50,
        wcet_ticks: int = 4,
        deadline_ticks: int = 50,
        initial_work_ticks: Optional[int] = None,
    ) -> KernelThread:
        """Spawn a kernel thread bound to an APS partition across 256 priority levels."""
        if not (MIN_PRIORITY <= priority <= MAX_PRIORITY):
            raise ValueError(f"Priority {priority} must be within 0..{MAX_PRIORITY}")
        part = next((p for p in self.partitions.values() if p.name == partition_name), None)
        if part is None:
            raise KeyError(f"Unknown APS partition: {partition_name}")
        tid = self._next_tid
        self._next_tid += 1
        work = wcet_ticks if initial_work_ticks is None else initial_work_ticks
        thread = KernelThread(
            tid=tid,
            name=name,
            base_priority=priority,
            partition_id=part.partition_id,
            period_ticks=max(1, int(period_ticks)),
            wcet_ticks=max(1, int(wcet_ticks)),
            deadline_ticks=max(1, int(deadline_ticks)),
            remaining_work_ticks=max(0, int(work)),
            next_release_tick=max(1, int(period_ticks)),
            current_activation_tick=self.current_tick,
        )
        self.threads[tid] = thread
        if thread.remaining_work_ticks > 0:
            self._enqueue_ready(tid)
        else:
            thread.state = ThreadState.SLEEPING
        return thread

    def create_mutex(self, name: str, prio_inherit: Optional[bool] = None) -> PriorityInheritanceMutex:
        """Create a real-time mutex with configurable priority inheritance protocol."""
        mid = self._next_mutex_id
        self._next_mutex_id += 1
        use_pi = self.prio_inherit_enabled if prio_inherit is None else bool(prio_inherit)
        mutex = PriorityInheritanceMutex(mutex_id=mid, name=name, prio_inherit_enabled=use_pi)
        self.mutexes[mid] = mutex
        return mutex

    def channel_create(self, owner_tid: int, flags: int = 0x0001, max_depth: int = 256) -> int:
        """Simulate QNX ChannelCreate(flags) returning a unique channel ID."""
        if owner_tid not in self.threads:
            raise KeyError(f"Invalid owner thread tid={owner_tid}")
        chid = self._next_chid
        self._next_chid += 1
        self.channels[chid] = QnxChannel(
            chid=chid,
            flags=flags,
            owner_tid=owner_tid,
            max_queue_depth=max_depth,
        )
        return chid

    def connect_attach(self, nd: int, pid: int, chid: int, index: int = 0x40000000, flags: int = 0) -> int:
        """Simulate QNX ConnectAttach returning a side-channel connection ID (coid)."""
        if chid not in self.channels:
            raise KeyError(f"Channel {chid} does not exist")
        coid = self._next_coid
        self._next_coid += 1
        self.connections[coid] = QnxConnection(
            coid=coid,
            nd=nd,
            pid=pid,
            chid=chid,
            index=index,
            flags=flags,
        )
        return coid

    def msg_send_pulse(self, coid: int, priority: int, code: int, value: int) -> QnxPulse:
        """Simulate QNX MsgSendPulse(coid, priority, code, value)."""
        conn = self.connections.get(coid)
        if conn is None or conn.detached:
            raise ValueError(f"Invalid or detached coid={coid}")
        if not (MIN_PRIORITY <= priority <= MAX_PRIORITY):
            raise ValueError(f"Pulse priority {priority} out of 0..{MAX_PRIORITY}")
        ch = self.channels[conn.chid]
        pulse = QnxPulse(
            code=int(code),
            value=int(value),
            priority=int(priority),
            scoid=coid,
            timestamp_tick=self.current_tick,
        )
        enqueued = ch.enqueue_pulse(pulse)
        if enqueued:
            self.pulse_trace.append(pulse)
            if ch.waiting_receivers:
                recv_tid = ch.waiting_receivers.popleft()
                recv = self.threads.get(recv_tid)
                if recv and recv.state == ThreadState.BLOCKED_RECEIVE:
                    recv.blocked_on_channel = None
                    recv.state = ThreadState.READY
                    if recv.remaining_work_ticks <= 0:
                        recv.remaining_work_ticks = 1
                    self._enqueue_ready(recv_tid)
        return pulse

    def msg_receive_pulse(self, chid: int, receiver_tid: Optional[int] = None) -> Optional[QnxPulse]:
        """Simulate QNX MsgReceivePulse(chid, &pulse, sizeof(pulse), NULL)."""
        ch = self.channels.get(chid)
        if ch is None:
            raise KeyError(f"Channel {chid} does not exist")
        pulse = ch.pop_pulse()
        if pulse is not None:
            return pulse
        if receiver_tid is not None and receiver_tid in self.threads:
            thread = self.threads[receiver_tid]
            thread.state = ThreadState.BLOCKED_RECEIVE
            thread.blocked_on_channel = chid
            self._remove_ready(receiver_tid)
            if receiver_tid not in ch.waiting_receivers:
                ch.waiting_receivers.append(receiver_tid)
        return None

    def _enqueue_ready(self, tid: int) -> None:
        thread = self.threads[tid]
        if thread.state in (ThreadState.BLOCKED_MUTEX, ThreadState.BLOCKED_RECEIVE, ThreadState.TERMINATED):
            return
        thread.state = ThreadState.READY
        q = self.priority_ready_queues[thread.effective_priority]
        if tid not in q:
            q.append(tid)

    def _remove_ready(self, tid: int) -> None:
        thread = self.threads[tid]
        for prio_q in self.priority_ready_queues:
            if tid in prio_q:
                prio_q.remove(tid)

    def _recompute_effective_priority(self, tid: int, visited: Optional[Set[int]] = None) -> None:
        """Recompute priority through transitive mutex ownership chains."""
        if visited is None:
            visited = set()
        if tid in visited:
            return
        visited.add(tid)
        thread = self.threads[tid]
        old_prio = thread.effective_priority
        target = thread.base_priority
        for mid in thread.held_mutexes:
            mutex = self.mutexes[mid]
            if not mutex.prio_inherit_enabled:
                continue
            for waiter_tid in mutex.waiters:
                waiter = self.threads[waiter_tid]
                if waiter.effective_priority > target:
                    target = waiter.effective_priority
        if target != old_prio:
            was_ready = tid in self.priority_ready_queues[old_prio]
            if was_ready:
                self.priority_ready_queues[old_prio].remove(tid)
            thread.effective_priority = target
            if target > old_prio:
                thread.inherited_boosts_received += 1
            if was_ready and thread.state == ThreadState.READY:
                self.priority_ready_queues[target].append(tid)

    def detect_deadlock(self, raise_on_cycle: bool = False) -> Optional[DeadlockIncident]:
        """Run wait-for graph cycle detection across threads and mutex owners."""
        wait_edge: Dict[int, Tuple[int, int]] = {}
        for tid, thread in self.threads.items():
            if thread.state == ThreadState.BLOCKED_MUTEX and thread.blocked_on_mutex is not None:
                mutex = self.mutexes[thread.blocked_on_mutex]
                if mutex.owner_tid is not None:
                    wait_edge[tid] = (mutex.owner_tid, mutex.mutex_id)

        for start_tid in sorted(wait_edge.keys()):
            path: List[int] = [start_tid]
            mids: List[int] = []
            seen: Dict[int, int] = {start_tid: 0}
            curr = start_tid
            while curr in wait_edge:
                nxt_tid, mid = wait_edge[curr]
                mids.append(mid)
                if nxt_tid in seen:
                    idx = seen[nxt_tid]
                    cycle_tids = path[idx:] + [nxt_tid]
                    cycle_mids = mids[idx:]
                    incident = DeadlockIncident(
                        tick=self.current_tick,
                        cycle_tids=cycle_tids,
                        mutex_ids=cycle_mids,
                        resolved=False,
                    )
                    self.deadlock_incidents.append(incident)
                    if raise_on_cycle:
                        raise DeadlockDetectedError(cycle_tids, cycle_mids)
                    return incident
                seen[nxt_tid] = len(path)
                path.append(nxt_tid)
                curr = nxt_tid
        return None

    def mutex_lock(self, tid: int, mutex_id: int, raise_on_deadlock: bool = True) -> bool:
        """Acquire mutex or block with priority inheritance + wait-for deadlock detection."""
        thread = self.threads[tid]
        mutex = self.mutexes[mutex_id]

        if mutex.owner_tid is None:
            mutex.owner_tid = tid
            mutex.recursion_count = 1
            if mutex_id not in thread.held_mutexes:
                thread.held_mutexes.append(mutex_id)
            return True

        if mutex.owner_tid == tid:
            mutex.recursion_count += 1
            return True

        thread.state = ThreadState.BLOCKED_MUTEX
        thread.blocked_on_mutex = mutex_id
        self._remove_ready(tid)
        if tid not in mutex.waiters:
            mutex.waiters.append(tid)

        cycle = self.detect_deadlock(raise_on_cycle=raise_on_deadlock)
        if cycle is not None:
            thread.state = ThreadState.READY
            thread.blocked_on_mutex = None
            if tid in mutex.waiters:
                mutex.waiters.remove(tid)
            self._enqueue_ready(tid)
            return False

        if mutex.prio_inherit_enabled:
            curr_mid: Optional[int] = mutex_id
            visited_tids: Set[int] = set()
            while curr_mid is not None:
                m_obj = self.mutexes[curr_mid]
                owner_id = m_obj.owner_tid
                if owner_id is None or owner_id in visited_tids:
                    break
                visited_tids.add(owner_id)
                owner = self.threads[owner_id]
                before_p = owner.effective_priority
                self._recompute_effective_priority(owner_id, visited=set())
                if owner.effective_priority > before_p:
                    m_obj.elevation_events += 1
                    if owner.effective_priority > m_obj.max_inherited_priority:
                        m_obj.max_inherited_priority = owner.effective_priority
                curr_mid = owner.blocked_on_mutex if owner.state == ThreadState.BLOCKED_MUTEX else None
        return False

    def mutex_unlock(self, tid: int, mutex_id: int) -> Optional[int]:
        """Release mutex, drop inherited priority boost, and wake highest-priority waiter."""
        thread = self.threads[tid]
        mutex = self.mutexes[mutex_id]
        if mutex.owner_tid != tid:
            raise PermissionError(f"Thread T{tid} cannot unlock mutex {mutex_id} owned by T{mutex.owner_tid}")

        if mutex.recursion_count > 1:
            mutex.recursion_count -= 1
            return tid

        mutex.recursion_count = 0
        mutex.owner_tid = None
        if mutex_id in thread.held_mutexes:
            thread.held_mutexes.remove(mutex_id)
        self._recompute_effective_priority(tid)

        if not mutex.waiters:
            return None

        mutex.waiters.sort(key=lambda wid: (-self.threads[wid].effective_priority, wid))
        next_tid = mutex.waiters.pop(0)
        next_thread = self.threads[next_tid]
        next_thread.blocked_on_mutex = None
        mutex.owner_tid = next_tid
        mutex.recursion_count = 1
        if mutex_id not in next_thread.held_mutexes:
            next_thread.held_mutexes.append(mutex_id)
        next_thread.state = ThreadState.READY
        self._recompute_effective_priority(next_tid)
        self._enqueue_ready(next_tid)

        if next_tid in self._open_inversion_by_tid:
            inv = self._open_inversion_by_tid.pop(next_tid)
            self.inversion_incidents.append(
                InversionIncident(
                    start_tick=inv["start_tick"],
                    end_tick=self.current_tick,
                    duration_ticks=max(0, self.current_tick - inv["start_tick"]),
                    high_tid=next_tid,
                    medium_tid=inv["medium_tid"],
                    low_owner_tid=tid,
                    mutex_id=mutex_id,
                    mitigated_by_pi=mutex.prio_inherit_enabled,
                )
            )
        return next_tid

    def _select_next_tid(self) -> Optional[int]:
        """Pick highest-priority ready thread obeying APS budget when system is overloaded."""
        candidates: List[int] = []
        for prio in range(MAX_PRIORITY, MIN_PRIORITY - 1, -1):
            q = self.priority_ready_queues[prio]
            if q:
                candidates.extend(q)
        if not candidates:
            return None

        if not self.aps_enforced or len(self.partitions) <= 1:
            return candidates[0]

        for tid in candidates:
            part = self.partitions[self.threads[tid].partition_id]
            if part.has_guaranteed_budget(self.aps_window_ticks):
                return tid

        for tid in candidates:
            part = self.partitions[self.threads[tid].partition_id]
            part.throttled_ticks += 1
        return candidates[0]

    def _record_inversion_if_preempted(self, running_tid: int) -> None:
        running_t = self.threads[running_tid]
        for tid, waiter in self.threads.items():
            if waiter.state != ThreadState.BLOCKED_MUTEX or waiter.blocked_on_mutex is None:
                continue
            mutex = self.mutexes[waiter.blocked_on_mutex]
            if mutex.owner_tid is None:
                continue
            owner = self.threads[mutex.owner_tid]
            if waiter.base_priority > running_t.base_priority > owner.base_priority:
                waiter.inversion_ticks_suffered += 1
                mutex.total_contended_ticks += 1
                if tid not in self._open_inversion_by_tid:
                    self._open_inversion_by_tid[tid] = {
                        "start_tick": self.current_tick,
                        "medium_tid": running_tid,
                    }

    def step_tick(self) -> Optional[int]:
        """Advance scheduler by 1 deterministic microkernel tick."""
        if self.active_tid is not None:
            prev_active = self.threads[self.active_tid]
            if prev_active.state == ThreadState.RUNNING and prev_active.remaining_work_ticks > 0:
                prev_active.state = ThreadState.READY
                q_prev = self.priority_ready_queues[prev_active.effective_priority]
                if self.active_tid not in q_prev:
                    q_prev.appendleft(self.active_tid)

        for tid, thread in self.threads.items():
            if thread.state == ThreadState.SLEEPING and self.current_tick >= thread.next_release_tick:
                thread.remaining_work_ticks = thread.wcet_ticks
                thread.current_activation_tick = self.current_tick
                thread.next_release_tick = self.current_tick + thread.period_ticks
                self._enqueue_ready(tid)

        chosen_tid = self._select_next_tid()
        if self.active_tid is not None and chosen_tid != self.active_tid:
            prev = self.threads[self.active_tid]
            if prev.state == ThreadState.READY and prev.remaining_work_ticks > 0:
                prev.preemptions += 1

        for pid, part in self.partitions.items():
            is_active = chosen_tid is not None and self.threads[chosen_tid].partition_id == pid
            part.record_tick(is_active, self.aps_window_ticks)

        if chosen_tid is not None:
            chosen = self.threads[chosen_tid]
            self._remove_ready(chosen_tid)
            chosen.state = ThreadState.RUNNING
            self.active_tid = chosen_tid
            self._record_inversion_if_preempted(chosen_tid)

            if chosen.remaining_work_ticks > 0:
                chosen.remaining_work_ticks -= 1
            if chosen.remaining_work_ticks == 0:
                response_ticks = max(1, (self.current_tick + 1) - chosen.current_activation_tick)
                chosen.last_response_ticks = response_ticks
                if response_ticks > chosen.max_response_ticks:
                    chosen.max_response_ticks = response_ticks
                if response_ticks > chosen.deadline_ticks:
                    chosen.deadline_misses += 1
                chosen.completions += 1
                self.response_samples_ticks.append(response_ticks)
                chosen.state = ThreadState.SLEEPING
                self.active_tid = None
        else:
            self.active_tid = None

        self.current_tick += 1
        return chosen_tid

    def run(self, total_ticks: int) -> SimulationSummary:
        """Execute scheduler for total_ticks and compile full telemetry summary."""
        for _ in range(max(0, int(total_ticks))):
            self.step_tick()

        sorted_resp = sorted(r * self.tick_duration_us for r in self.response_samples_ticks)
        max_resp = sorted_resp[-1] if sorted_resp else 0.0
        p95_resp = _percentile(sorted_resp, 95.0)
        p99_resp = _percentile(sorted_resp, 99.0)

        pulses_sent = sum(c.pulses_enqueued for c in self.channels.values())
        pulses_recv = sum(c.pulses_received for c in self.channels.values())
        drops = sum(c.overflow_drops for c in self.channels.values())
        misses = sum(t.deadline_misses for t in self.threads.values())
        total_inv_ticks = sum(t.inversion_ticks_suffered for t in self.threads.values())
        elev_count = sum(m.elevation_events for m in self.mutexes.values())

        aps_util = {
            p.name: (p.total_ticks_consumed / float(max(1, self.current_tick)))
            for p in self.partitions.values()
        }
        t_metrics = {
            t.name: {
                "base_priority": float(t.base_priority),
                "effective_priority": float(t.effective_priority),
                "completions": float(t.completions),
                "preemptions": float(t.preemptions),
                "deadline_misses": float(t.deadline_misses),
                "max_response_us": round(t.max_response_ticks * self.tick_duration_us, 3),
                "inversion_us": round(t.inversion_ticks_suffered * self.tick_duration_us, 3),
                "inherited_boosts": float(t.inherited_boosts_received),
            }
            for t in self.threads.values()
        }

        return SimulationSummary(
            total_ticks=self.current_tick,
            tick_duration_us=self.tick_duration_us,
            prio_inherit_enabled=self.prio_inherit_enabled,
            aps_enforced=self.aps_enforced,
            priority_levels=PRIORITY_LEVELS,
            pulses_sent=pulses_sent,
            pulses_received=pulses_recv,
            pulse_drop_count=drops,
            deadline_misses=misses,
            max_response_us=max_resp,
            p95_response_us=p95_resp,
            p99_response_us=p99_resp,
            inversion_incidents=list(self.inversion_incidents),
            total_inversion_us=total_inv_ticks * self.tick_duration_us,
            deadlocks_detected=list(self.deadlock_incidents),
            aps_partition_utilization=aps_util,
            thread_metrics=t_metrics,
            elevation_count=elev_count,
        )


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * float(n - 1)
    lo = int(rank)
    hi = min(n - 1, lo + 1)
    frac = rank - float(lo)
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def simulate_priority_inversion_scenario(
    prio_inherit_enabled: bool = True,
    low_hold_ticks: int = 12,
    medium_burst_ticks: int = 80,
    tick_duration_us: float = 10.0,
) -> Dict[str, object]:
    """Run controlled classic Mars-Pathfinder priority inversion test on 256-level kernel."""
    sim = QnxMicrokernelSimulator(
        tick_duration_us=tick_duration_us,
        prio_inherit_enabled=prio_inherit_enabled,
        aps_enforced=False,
    )
    mutex = sim.create_mutex("shared_actuator_bus", prio_inherit=prio_inherit_enabled)
    low = sim.create_thread("telemetry_logger", priority=12, period_ticks=2000, wcet_ticks=low_hold_ticks, deadline_ticks=1500, initial_work_ticks=low_hold_ticks)
    med = sim.create_thread("network_codec", priority=120, period_ticks=2000, wcet_ticks=medium_burst_ticks, deadline_ticks=1500, initial_work_ticks=0)
    high = sim.create_thread("safety_watchdog", priority=240, period_ticks=2000, wcet_ticks=3, deadline_ticks=50, initial_work_ticks=0)

    chid = sim.channel_create(high.tid)
    coid = sim.connect_attach(0, 0, chid)

    sim.mutex_lock(low.tid, mutex.mutex_id)
    for _ in range(2):
        sim.step_tick()

    high.remaining_work_ticks = high.wcet_ticks
    high.current_activation_tick = sim.current_tick
    sim._enqueue_ready(high.tid)
    sim.mutex_lock(high.tid, mutex.mutex_id)

    med.remaining_work_ticks = medium_burst_ticks
    med.current_activation_tick = sim.current_tick
    sim._enqueue_ready(med.tid)

    low_remaining_cs = max(1, low_hold_ticks - 2)
    while sim.current_tick < 250:
        running = sim.step_tick()
        if running == low.tid and mutex.owner_tid == low.tid:
            low_remaining_cs -= 1
            if low_remaining_cs <= 0:
                sim.mutex_unlock(low.tid, mutex.mutex_id)
        if mutex.owner_tid == high.tid and high.remaining_work_ticks == 0:
            sim.mutex_unlock(high.tid, mutex.mutex_id)
            sim.msg_send_pulse(coid, high.base_priority, PulseCode.HEARTBEAT.value, sim.current_tick)
            sim.msg_receive_pulse(chid)
            break

    summary = sim.run(10)
    watchdog_metrics = summary.thread_metrics["safety_watchdog"]
    return {
        "prio_inherit_enabled": prio_inherit_enabled,
        "watchdog_max_response_us": watchdog_metrics["max_response_us"],
        "watchdog_inversion_us": watchdog_metrics["inversion_us"],
        "watchdog_deadline_misses": int(watchdog_metrics["deadline_misses"]),
        "elevation_events": mutex.elevation_events,
        "max_inherited_priority": mutex.max_inherited_priority,
        "pulses_verified": summary.pulses_received,
    }
