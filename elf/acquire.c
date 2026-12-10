/*
 * acquire.c - 采集进程（试扫样例，Linux ELF）
 *
 * 创建并独占初始化 POSIX 共享帧区，按 stdin 命令逐行工作：
 *
 *   FILM <片号> <上行g0,..,g7> <下行g0,..,g7>
 *       开始一张片：分配下一个槽（两个槽轮转），登记片号目录，
 *       先写该槽上行灰度（连同上行片号标签）。
 *       此后进程停在上/下行之间，等 STEP 才写下行——
 *       这期间验片进程可照常读槽。
 *   STEP
 *       把当前片的下行灰度写入同一槽（连同下行片号标签）。
 *   RESTORE <槽号> <片号> <seq> <上行csv> <下行csv> [作废片号]
 *       恢复接管时使用：把指定槽整体重写为某张完整旧片（片号为 0
 *       时清空该槽），把轮转计数 seq 回退到该片开始前，
 *       并可顺手清掉被作废的未完片目录项。
 *   PING / QUIT
 *
 * 启动参数：
 *   （无参数）   重建干净帧区（/v1/reset 使用）
 *   --attach     不重建、不清空，挂接既有帧区继续轮转
 *                （POST /v1/recover 拉起的新采集 ELF 使用）
 *
 * 每条命令回一行：OK ... 或 ERR ...，便于驱动程序同步。
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "shared.h"

static gsb_shared_t *g_shm;

static void die(const char *msg)
{
    perror(msg);
    exit(1);
}

static void sleep_ms(int ms)
{
    struct timespec ts = { 0, (long)ms * 1000 * 1000 };
    nanosleep(&ts, NULL);
}

/*
 * 采集进程是帧区的属主。
 * attach=0：每次启动都重建为干净状态（reset）。
 * attach=1：接管原共享帧区，保留目录、轮转计数与各槽内容（recover）。
 */
static gsb_shared_t *shm_open_region(int attach)
{
    int fd = shm_open(GSB_SHM_NAME, O_RDWR | O_CREAT, 0600);
    if (fd < 0)
        die("shm_open");
    if (!attach) {
        if (ftruncate(fd, sizeof(gsb_shared_t)) < 0)
            die("ftruncate");
    }
    void *p = mmap(NULL, sizeof(gsb_shared_t), PROT_READ | PROT_WRITE,
                   MAP_SHARED, fd, 0);
    if (p == MAP_FAILED)
        die("mmap");
    close(fd);
    g_shm = (gsb_shared_t *)p;
    if (!attach) {
        memset(p, 0, sizeof(gsb_shared_t));
        g_shm->magic = GSB_MAGIC;
        return g_shm;
    }
    /* 接管：等原帧区就绪（正常情况下它一直在 /dev/shm 中）。 */
    for (int i = 0; i < 500 && g_shm->magic != GSB_MAGIC; i++)
        sleep_ms(10);
    if (g_shm->magic != GSB_MAGIC) {
        fprintf(stderr, "attach: bad magic\n");
        exit(1);
    }
    return g_shm;
}

/* 解析 "g0,g1,...,g7" 共 GSB_ROW_LEN 个 0..65535 的灰度值 */
static int parse_row(const char *s, uint16_t *out)
{
    for (int i = 0; i < GSB_ROW_LEN; i++) {
        char *end;
        long v = strtol(s, &end, 10);
        if (end == s || v < 0 || v > 65535)
            return -1;
        out[i] = (uint16_t)v;
        if (i < GSB_ROW_LEN - 1) {
            if (*end != ',')
                return -1;
            s = end + 1;
        } else if (*end != '\0' && *end != '\n' && *end != ' ') {
            return -1;
        }
    }
    return 0;
}

static int dir_put(uint32_t film_no, uint32_t slot)
{
    int free_idx = -1;
    for (int i = 0; i < GSB_DIR_CAP; i++) {
        if (g_shm->dir[i].film_no == film_no) {
            g_shm->dir[i].slot = slot;
            return 0;
        }
        if (g_shm->dir[i].film_no == 0 && free_idx < 0)
            free_idx = i;
    }
    if (free_idx < 0)
        return -1;
    g_shm->dir[free_idx].film_no = film_no;
    g_shm->dir[free_idx].slot = slot;
    return 0;
}

static void dir_remove(uint32_t film_no)
{
    for (int i = 0; i < GSB_DIR_CAP; i++) {
        if (g_shm->dir[i].film_no == film_no) {
            g_shm->dir[i].film_no = 0;
            g_shm->dir[i].slot = 0;
        }
    }
}

int main(int argc, char **argv)
{
    uint32_t cur_film = 0, cur_slot = 0;
    uint16_t pending_lower[GSB_ROW_LEN];
    int held = 0; /* 1 = 停在上/下行之间，下行待写 */
    int attach = 0;
    char line[1024];

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--attach") == 0)
            attach = 1;
        else
            fprintf(stderr, "unknown argument: %s\n", argv[i]);
    }

    shm_open_region(attach);
    printf("READY acquire%s\n", attach ? " attach" : " create");
    fflush(stdout);

    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "FILM ", 5) == 0) {
            unsigned long film;
            char upper_s[128], lower_s[128];
            uint16_t up[GSB_ROW_LEN], lo[GSB_ROW_LEN];
            uint32_t slot;

            if (held) {
                printf("ERR held film=%u\n", cur_film);
                goto out;
            }
            if (sscanf(line + 5, "%lu %127s %127s", &film, upper_s, lower_s) != 3 ||
                film == 0 || film > 0x7fffffffUL) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (parse_row(upper_s, up) < 0 || parse_row(lower_s, lo) < 0) {
                printf("ERR bad-row\n");
                goto out;
            }
            slot = g_shm->seq % GSB_SLOTS; /* 两个帧槽轮转 */
            if (dir_put((uint32_t)film, slot) < 0) {
                printf("ERR dir-full\n");
                goto out;
            }
            g_shm->seq++;
            /* 只写上行：下行仍保留上一张片的灰度与片号标签 */
            g_shm->slots[slot].upper_film = (uint32_t)film;
            memcpy(g_shm->slots[slot].upper, up, sizeof up);
            memcpy(pending_lower, lo, sizeof lo);
            cur_film = (uint32_t)film;
            cur_slot = slot;
            held = 1;
            printf("OK UPPER film=%u slot=%u seq=%u\n", cur_film, cur_slot,
                   g_shm->seq);
        } else if (strncmp(line, "STEP", 4) == 0) {
            if (!held) {
                printf("ERR not-held\n");
                goto out;
            }
            g_shm->slots[cur_slot].lower_film = cur_film;
            memcpy(g_shm->slots[cur_slot].lower, pending_lower,
                   sizeof pending_lower);
            held = 0;
            printf("OK LOWER film=%u slot=%u\n", cur_film, cur_slot);
        } else if (strncmp(line, "RESTORE ", 8) == 0) {
            unsigned long slot, film, seq, void_film = 0;
            char upper_s[128], lower_s[128];
            uint16_t up[GSB_ROW_LEN], lo[GSB_ROW_LEN];
            int n;

            n = sscanf(line + 8, "%lu %lu %lu %127s %127s %lu",
                       &slot, &film, &seq, upper_s, lower_s, &void_film);
            if (n < 5 || slot >= GSB_SLOTS || film > 0x7fffffffUL ||
                seq > 0xffffffffUL || void_film > 0x7fffffffUL) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (parse_row(upper_s, up) < 0 || parse_row(lower_s, lo) < 0) {
                printf("ERR bad-row\n");
                goto out;
            }
            gsb_slot_t *s = &g_shm->slots[slot];
            if (film != 0) {
                /* 该槽整体恢复为一张完整旧片：两行标签与灰度都写回 */
                s->upper_film = (uint32_t)film;
                s->lower_film = (uint32_t)film;
                memcpy(s->upper, up, sizeof up);
                memcpy(s->lower, lo, sizeof lo);
                if (dir_put((uint32_t)film, (uint32_t)slot) < 0) {
                    printf("ERR dir-full\n");
                    goto out;
                }
            } else {
                /* 曝光前该槽为空：清标签、清灰度 */
                s->upper_film = 0;
                s->lower_film = 0;
                memset(s->upper, 0, sizeof s->upper);
                memset(s->lower, 0, sizeof s->lower);
            }
            g_shm->seq = (uint32_t)seq; /* 回退轮转计数，新片仍从该槽起转 */
            if (void_film != 0)
                dir_remove((uint32_t)void_film);
            /* 新接管进程本地没有在途片 */
            held = 0;
            cur_film = 0;
            cur_slot = 0;
            printf("OK RESTORE slot=%lu film=%lu seq=%lu\n", slot, film, seq);
        } else if (strncmp(line, "PING", 4) == 0) {
            printf("OK PONG\n");
        } else if (strncmp(line, "QUIT", 4) == 0) {
            break;
        } else {
            printf("ERR unknown-command\n");
        }
out:
        fflush(stdout);
    }
    return 0;
}
