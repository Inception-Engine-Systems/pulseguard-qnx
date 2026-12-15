#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef __QNXNTO__
#include <sys/netmgr.h>
#include <sys/neutrino.h>
#include <sys/siginfo.h>
#endif

#define PG_JOINT_TORQUE_MIN_NM (-18.0)
#define PG_JOINT_TORQUE_MAX_NM (18.0)
#define PG_JOINT_VELOCITY_MAX_RAD_S (2.2)
#define PG_INFUSION_MIN_ML_HR (0.5)
#define PG_INFUSION_MAX_ML_HR (120.0)
#define PG_OCCLUSION_MAX_PSI (18.5)
#define PG_DEADLINE_US (500.0)
#define PG_CUTOFF_BUDGET_US (250.0)
#define PG_WATCHDOG_PRIO (21)
#define PG_MAX_SAMPLES (100000U)

#ifndef _PULSE_CODE_MINAVAIL
#define _PULSE_CODE_MINAVAIL (0)
#endif

#define PG_PULSE_HEARTBEAT (_PULSE_CODE_MINAVAIL + 1)
#define PG_PULSE_SAFE_HALT (_PULSE_CODE_MINAVAIL + 2)
#define PG_PULSE_SHUTDOWN (_PULSE_CODE_MINAVAIL + 3)

typedef enum {
    PG_OK = 0,
    PG_FAULT_TORQUE = 1,
    PG_FAULT_INFUSION = 2,
    PG_FAULT_WATCHDOG_MISS = 3,
    PG_FAULT_OCCLUSION = 4,
    PG_FAULT_VELOCITY = 5
} pg_status_t;

typedef struct {
    uint64_t cycle;
    double joint_torque_nm;
    double joint_velocity_rad_s;
    double infusion_rate_ml_hr;
    double occlusion_psi;
    double latency_us;
    pg_status_t status;
    bool safe_halt_engaged;
    bool prio_inherit_active;
} pg_frame_t;

#ifdef __QNXNTO__
typedef struct {
    int chid;
    int coid;
    pthread_t thread;
    bool active;
    uint32_t pulses_received;
    uint32_t halt_pulses_received;
} pg_qnx_watchdog_t;
#endif

typedef struct {
    pthread_mutex_t lock;
    bool prio_inherit_enabled;
    bool disable_prio_inherit;
    bool inject_torque_fault;
    bool inject_infusion_fault;
    bool inject_occlusion_fault;
    bool inject_velocity_fault;
    bool inject_prio_inversion;
    bool emit_frames;
    uint32_t cycles;
    double min_latency_us;
    double mean_latency_us;
    double p50_latency_us;
    double p95_latency_us;
    double p99_latency_us;
    double p9999_latency_us;
    double max_latency_us;
    double fault_trip_us;
    double inversion_delay_us;
    uint32_t fault_count;
    uint32_t torque_faults;
    uint32_t infusion_faults;
    uint32_t occlusion_faults;
    uint32_t velocity_faults;
    uint32_t deadline_misses;
    uint32_t qnx_ipc_pulses_verified;
    bool safe_halt_latched;
    double *samples_us;
#ifdef __QNXNTO__
    pg_qnx_watchdog_t qnx_wd;
#endif
} pg_arbiter_t;

static double elapsed_us(struct timespec start, struct timespec end) {
    double sec = (double)(end.tv_sec - start.tv_sec);
    double nsec = (double)(end.tv_nsec - start.tv_nsec);
    return (sec * 1e6) + (nsec / 1e3);
}

static int cmp_double_asc(const void *a, const void *b) {
    double da = *(const double *)a;
    double db = *(const double *)b;
    if (da < db) {
        return -1;
    }
    if (da > db) {
        return 1;
    }
    return 0;
}

static double percentile_sorted(const double *sorted, uint32_t count, double pct) {
    if (count == 0 || sorted == NULL) {
        return 0.0;
    }
    if (count == 1) {
        return sorted[0];
    }
    double rank = (pct / 100.0) * (double)(count - 1U);
    uint32_t lo = (uint32_t)rank;
    uint32_t hi = lo + 1U;
    if (hi >= count) {
        return sorted[count - 1U];
    }
    double frac = rank - (double)lo;
    return sorted[lo] + frac * (sorted[hi] - sorted[lo]);
}

static pg_status_t validate_actuators(
    double torque_nm,
    double velocity_rad_s,
    double infusion_ml_hr,
    double occlusion_psi
) {
    if (!isfinite(torque_nm) || torque_nm < PG_JOINT_TORQUE_MIN_NM || torque_nm > PG_JOINT_TORQUE_MAX_NM) {
        return PG_FAULT_TORQUE;
    }
    if (!isfinite(velocity_rad_s) || fabs(velocity_rad_s) > PG_JOINT_VELOCITY_MAX_RAD_S) {
        return PG_FAULT_VELOCITY;
    }
    if (!isfinite(infusion_ml_hr) || infusion_ml_hr < PG_INFUSION_MIN_ML_HR || infusion_ml_hr > PG_INFUSION_MAX_ML_HR) {
        return PG_FAULT_INFUSION;
    }
    if (!isfinite(occlusion_psi) || occlusion_psi < 0.0 || occlusion_psi > PG_OCCLUSION_MAX_PSI) {
        return PG_FAULT_OCCLUSION;
    }
    return PG_OK;
}

#ifdef __QNXNTO__
static void *qnx_watchdog_server_thread(void *ctx) {
    pg_qnx_watchdog_t *wd = (pg_qnx_watchdog_t *)ctx;
    struct _pulse pulse;
    for (;;) {
        int rcvid = MsgReceivePulse(wd->chid, &pulse, sizeof(pulse), NULL);
        if (rcvid < 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (pulse.code == PG_PULSE_SHUTDOWN) {
            break;
        }
        if (pulse.code == PG_PULSE_HEARTBEAT) {
            wd->pulses_received++;
        } else if (pulse.code == PG_PULSE_SAFE_HALT) {
            wd->pulses_received++;
            wd->halt_pulses_received++;
        }
    }
    return NULL;
}

static int qnx_watchdog_start(pg_qnx_watchdog_t *wd) {
    memset(wd, 0, sizeof(*wd));
    wd->chid = ChannelCreate(_NTO_CHF_PRIVATE);
    if (wd->chid < 0) {
        return -1;
    }
    wd->coid = ConnectAttach(ND_LOCAL_NODE, 0, wd->chid, _NTO_SIDE_CHANNEL, 0);
    if (wd->coid < 0) {
        ChannelDestroy(wd->chid);
        wd->chid = -1;
        return -1;
    }
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = PG_WATCHDOG_PRIO;
    (void)pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
    (void)pthread_attr_setschedparam(&attr, &sp);
    int rc = pthread_create(&wd->thread, &attr, qnx_watchdog_server_thread, wd);
    pthread_attr_destroy(&attr);
    if (rc != 0) {
        ConnectDetach(wd->coid);
        ChannelDestroy(wd->chid);
        wd->coid = -1;
        wd->chid = -1;
        return -1;
    }
    wd->active = true;
    return 0;
}

static int qnx_send_heartbeat_pulse(pg_qnx_watchdog_t *wd, uint32_t cycle_id, pg_status_t status) {
    if (!wd->active || wd->coid < 0) {
        return -1;
    }
    int8_t code = (int8_t)(status == PG_OK ? PG_PULSE_HEARTBEAT : PG_PULSE_SAFE_HALT);
    return MsgSendPulse(wd->coid, PG_WATCHDOG_PRIO, code, (int)cycle_id);
}

static uint32_t qnx_watchdog_stop(pg_qnx_watchdog_t *wd) {
    if (!wd->active) {
        return 0;
    }
    (void)MsgSendPulse(wd->coid, PG_WATCHDOG_PRIO, (int8_t)PG_PULSE_SHUTDOWN, 0);
    (void)pthread_join(wd->thread, NULL);
    (void)ConnectDetach(wd->coid);
    (void)ChannelDestroy(wd->chid);
    wd->active = false;
    wd->coid = -1;
    wd->chid = -1;
    return wd->pulses_received;
}
#endif

static int init_arbiter(pg_arbiter_t *arbiter) {
    pthread_mutexattr_t attr;
    int rc = pthread_mutexattr_init(&attr);
    if (rc != 0) {
        return rc;
    }
    if (!arbiter->disable_prio_inherit) {
        rc = pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_INHERIT);
        if (rc == 0) {
            arbiter->prio_inherit_enabled = true;
        } else {
            arbiter->prio_inherit_enabled = false;
        }
    } else {
        (void)pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_NONE);
        arbiter->prio_inherit_enabled = false;
    }
    rc = pthread_mutex_init(&arbiter->lock, &attr);
    pthread_mutexattr_destroy(&attr);
    if (rc != 0) {
        return rc;
    }
#ifdef __QNXNTO__
    if (qnx_watchdog_start(&arbiter->qnx_wd) != 0) {
        pthread_mutex_destroy(&arbiter->lock);
        return -1;
    }
#endif
    return 0;
}

typedef struct {
    pg_arbiter_t *arbiter;
    pthread_mutex_t ready_lock;
    pthread_cond_t ready_cond;
    bool lock_acquired;
} pg_inversion_ctx_t;

static void *low_prio_telemetry_worker(void *ctx) {
    pg_inversion_ctx_t *ictx = (pg_inversion_ctx_t *)ctx;
    pg_arbiter_t *arbiter = ictx->arbiter;

    pthread_mutex_lock(&arbiter->lock);
    pthread_mutex_lock(&ictx->ready_lock);
    ictx->lock_acquired = true;
    pthread_cond_signal(&ictx->ready_cond);
    pthread_mutex_unlock(&ictx->ready_lock);

    if (arbiter->prio_inherit_enabled) {
        struct timespec t_start, t_now;
        clock_gettime(CLOCK_MONOTONIC, &t_start);
        for (;;) {
            clock_gettime(CLOCK_MONOTONIC, &t_now);
            if (elapsed_us(t_start, t_now) >= 25.0) {
                break;
            }
        }
    } else {
        struct timespec hold_ns = {0, 650000L};
        nanosleep(&hold_ns, NULL);
    }
    pthread_mutex_unlock(&arbiter->lock);
    return NULL;
}

static int run_arbiter_cycles(pg_arbiter_t *arbiter, pg_frame_t *last_frame) {
    double sum_lat = 0.0;
    arbiter->min_latency_us = 1e9;
    arbiter->max_latency_us = 0.0;
    arbiter->fault_trip_us = 0.0;
    arbiter->inversion_delay_us = 0.0;
    arbiter->fault_count = 0;
    arbiter->torque_faults = 0;
    arbiter->infusion_faults = 0;
    arbiter->occlusion_faults = 0;
    arbiter->velocity_faults = 0;
    arbiter->deadline_misses = 0;

    pthread_t helper;
    bool helper_started = false;
    pg_inversion_ctx_t ictx;
    memset(&ictx, 0, sizeof(ictx));
    ictx.arbiter = arbiter;

    if (arbiter->inject_prio_inversion) {
        pthread_mutex_init(&ictx.ready_lock, NULL);
        pthread_cond_init(&ictx.ready_cond, NULL);
        if (pthread_create(&helper, NULL, low_prio_telemetry_worker, &ictx) == 0) {
            helper_started = true;
            pthread_mutex_lock(&ictx.ready_lock);
            while (!ictx.lock_acquired) {
                pthread_cond_wait(&ictx.ready_cond, &ictx.ready_lock);
            }
            pthread_mutex_unlock(&ictx.ready_lock);
        }
    }

    uint32_t inv_cycle = arbiter->cycles > 2 ? 0U : 0U;

    for (uint32_t i = 0; i < arbiter->cycles; i++) {
        struct timespec t0, t1, tf0, tf1;
        clock_gettime(CLOCK_MONOTONIC, &t0);

        double torque = 6.2 + 3.1 * sin((double)i * 0.15);
        double velocity = 0.55 + 0.42 * cos((double)i * 0.12);
        double infusion = 24.0 + 4.0 * cos((double)i * 0.10);
        double occlusion_psi = 4.8 + 1.4 * sin((double)i * 0.09);

        if (arbiter->inject_torque_fault && i == arbiter->cycles / 2) {
            torque = 27.4;
        }
        if (arbiter->inject_infusion_fault && i == (arbiter->cycles / 2) + 1U) {
            infusion = 165.0;
        }
        if (arbiter->inject_occlusion_fault && i == (arbiter->cycles / 2) + 2U) {
            occlusion_psi = 24.6;
        }
        if (arbiter->inject_velocity_fault && i == (arbiter->cycles / 2) + 3U) {
            velocity = 3.45;
        }

        clock_gettime(CLOCK_MONOTONIC, &tf0);
        pthread_mutex_lock(&arbiter->lock);
        pg_status_t st = validate_actuators(torque, velocity, infusion, occlusion_psi);
        bool halt = (st != PG_OK);

#ifdef __QNXNTO__
        if (qnx_send_heartbeat_pulse(&arbiter->qnx_wd, i, st) != 0) {
            st = PG_FAULT_WATCHDOG_MISS;
            halt = true;
        }
#endif
        pthread_mutex_unlock(&arbiter->lock);
        clock_gettime(CLOCK_MONOTONIC, &tf1);

        clock_gettime(CLOCK_MONOTONIC, &t1);
        double lat = elapsed_us(t0, t1);
        if (arbiter->inject_prio_inversion && i == inv_cycle) {
            arbiter->inversion_delay_us = elapsed_us(tf0, tf1);
        }

        if (arbiter->samples_us != NULL) {
            arbiter->samples_us[i] = lat;
        }
        if (lat < arbiter->min_latency_us) {
            arbiter->min_latency_us = lat;
        }
        if (lat > arbiter->max_latency_us) {
            arbiter->max_latency_us = lat;
        }
        if (lat > PG_DEADLINE_US) {
            arbiter->deadline_misses++;
        }
        if (halt) {
            arbiter->fault_count++;
            arbiter->safe_halt_latched = true;
            double trip = elapsed_us(tf0, tf1);
            if (trip > arbiter->fault_trip_us) {
                arbiter->fault_trip_us = trip;
            }
            if (st == PG_FAULT_TORQUE) {
                arbiter->torque_faults++;
            } else if (st == PG_FAULT_INFUSION) {
                arbiter->infusion_faults++;
            } else if (st == PG_FAULT_OCCLUSION) {
                arbiter->occlusion_faults++;
            } else if (st == PG_FAULT_VELOCITY) {
                arbiter->velocity_faults++;
            }
        }
        sum_lat += lat;

        if (arbiter->emit_frames && (i < 64U || halt || i == arbiter->cycles - 1U)) {
            fprintf(
                stderr,
                "{\"type\":\"frame\",\"cycle\":%u,\"torque_nm\":%.3f,\"velocity_rad_s\":%.3f,"
                "\"infusion_ml_hr\":%.3f,\"occlusion_psi\":%.3f,\"latency_us\":%.3f,"
                "\"status\":%d,\"safe_halt\":%s}\n",
                i,
                torque,
                velocity,
                infusion,
                occlusion_psi,
                lat,
                (int)st,
                arbiter->safe_halt_latched ? "true" : "false"
            );
        }

        if (i == arbiter->cycles - 1U || halt) {
            last_frame->cycle = i;
            last_frame->joint_torque_nm = torque;
            last_frame->joint_velocity_rad_s = velocity;
            last_frame->infusion_rate_ml_hr = infusion;
            last_frame->occlusion_psi = occlusion_psi;
            last_frame->latency_us = lat;
            last_frame->status = st;
            last_frame->safe_halt_engaged = arbiter->safe_halt_latched;
            last_frame->prio_inherit_active = arbiter->prio_inherit_enabled;
        }
    }

    if (helper_started) {
        pthread_join(helper, NULL);
        pthread_cond_destroy(&ictx.ready_cond);
        pthread_mutex_destroy(&ictx.ready_lock);
    }

    if (arbiter->cycles == 0U) {
        arbiter->min_latency_us = 0.0;
    }
    arbiter->mean_latency_us = arbiter->cycles > 0U ? sum_lat / (double)arbiter->cycles : 0.0;
    if (arbiter->samples_us != NULL && arbiter->cycles > 0U) {
        qsort(arbiter->samples_us, arbiter->cycles, sizeof(double), cmp_double_asc);
        arbiter->p50_latency_us = percentile_sorted(arbiter->samples_us, arbiter->cycles, 50.0);
        arbiter->p95_latency_us = percentile_sorted(arbiter->samples_us, arbiter->cycles, 95.0);
        arbiter->p99_latency_us = percentile_sorted(arbiter->samples_us, arbiter->cycles, 99.0);
        arbiter->p9999_latency_us = percentile_sorted(arbiter->samples_us, arbiter->cycles, 99.99);
    }
    return 0;
}

int main(int argc, char **argv) {
    pg_arbiter_t arbiter;
    memset(&arbiter, 0, sizeof(arbiter));
    arbiter.cycles = 250;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--cycles") == 0 && i + 1 < argc) {
            long val = strtol(argv[++i], NULL, 10);
            if (val > 0 && (uint32_t)val <= PG_MAX_SAMPLES) {
                arbiter.cycles = (uint32_t)val;
            }
        } else if (strcmp(argv[i], "--inject-torque-fault") == 0) {
            arbiter.inject_torque_fault = true;
        } else if (strcmp(argv[i], "--inject-infusion-fault") == 0) {
            arbiter.inject_infusion_fault = true;
        } else if (strcmp(argv[i], "--inject-occlusion-fault") == 0) {
            arbiter.inject_occlusion_fault = true;
        } else if (strcmp(argv[i], "--inject-velocity-fault") == 0) {
            arbiter.inject_velocity_fault = true;
        } else if (strcmp(argv[i], "--inject-prio-inversion") == 0) {
            arbiter.inject_prio_inversion = true;
        } else if (strcmp(argv[i], "--disable-prio-inherit") == 0) {
            arbiter.disable_prio_inherit = true;
        } else if (strcmp(argv[i], "--emit-frames") == 0) {
            arbiter.emit_frames = true;
        }
    }

    arbiter.samples_us = (double *)calloc(arbiter.cycles, sizeof(double));
    if (arbiter.samples_us == NULL) {
        fprintf(stderr, "Failed to allocate latency sample buffer\n");
        return 1;
    }

    if (init_arbiter(&arbiter) != 0) {
        free(arbiter.samples_us);
        fprintf(stderr, "Failed to initialize priority-inheritance arbiter\n");
        return 1;
    }

    pg_frame_t last_frame;
    memset(&last_frame, 0, sizeof(last_frame));
    run_arbiter_cycles(&arbiter, &last_frame);
#ifdef __QNXNTO__
    arbiter.qnx_ipc_pulses_verified = qnx_watchdog_stop(&arbiter.qnx_wd);
#endif
    pthread_mutex_destroy(&arbiter.lock);
    free(arbiter.samples_us);
    arbiter.samples_us = NULL;

#ifdef __QNXNTO__
    const char *runtime_target = "QNX_NEUTRINO_8";
#else
    const char *runtime_target = "POSIX_RT_SANDBOX";
#endif

    printf(
        "{\"runtime\":\"%s\",\"cycles\":%u,\"prio_inherit\":%s,"
        "\"min_latency_us\":%.3f,\"mean_latency_us\":%.3f,"
        "\"p50_latency_us\":%.3f,\"p95_latency_us\":%.3f,"
        "\"p99_latency_us\":%.3f,\"p9999_latency_us\":%.3f,"
        "\"max_latency_us\":%.3f,\"fault_trip_us\":%.3f,"
        "\"inversion_delay_us\":%.3f,\"deadline_us\":%.1f,"
        "\"cutoff_budget_us\":%.1f,\"deadline_misses\":%u,"
        "\"fault_count\":%u,\"torque_faults\":%u,\"infusion_faults\":%u,"
        "\"occlusion_faults\":%u,\"velocity_faults\":%u,"
        "\"qnx_ipc_pulses_verified\":%u,\"last_safe_halt\":%s}\n",
        runtime_target,
        arbiter.cycles,
        arbiter.prio_inherit_enabled ? "true" : "false",
        arbiter.min_latency_us,
        arbiter.mean_latency_us,
        arbiter.p50_latency_us,
        arbiter.p95_latency_us,
        arbiter.p99_latency_us,
        arbiter.p9999_latency_us,
        arbiter.max_latency_us,
        arbiter.fault_trip_us,
        arbiter.inversion_delay_us,
        PG_DEADLINE_US,
        PG_CUTOFF_BUDGET_US,
        arbiter.deadline_misses,
        arbiter.fault_count,
        arbiter.torque_faults,
        arbiter.infusion_faults,
        arbiter.occlusion_faults,
        arbiter.velocity_faults,
        arbiter.qnx_ipc_pulses_verified,
        last_frame.safe_halt_engaged ? "true" : "false"
    );
    return 0;
}
