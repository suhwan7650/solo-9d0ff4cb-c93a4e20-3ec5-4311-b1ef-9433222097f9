/*
 * inspect.c - 验片进程（试扫样例，Linux ELF）
 *
 * 以只读方式挂接采集进程创建的共享帧区，按 stdin 命令逐行工作：
 *
 *   FILM <片号>
 *       查片号目录，找到该片"原来的槽"，读该槽上行灰度，
 *       回写实读灰度和上行的来源片号标签。
 *       此后进程停在上/下行之间，等 STEP 才读下行——
 *       这期间采集进程可照常写槽。
 *   STEP
 *       读同一槽的下行灰度与来源片号标签。
 *   DUMP
 *       回显各槽当前的行标签（排查用）。
 *   PING / QUIT
 *
 * 每条命令回一行：OK ... 或 ERR ...。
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

/* 验片进程只读挂接；采集进程可能尚未建好帧区，稍等重试。 */
static gsb_shared_t *shm_attach(void)
{
    int fd = -1;
    for (int i = 0; i < 50 && fd < 0; i++) {
        fd = shm_open(GSB_SHM_NAME, O_RDONLY, 0600);
        if (fd < 0) {
            struct timespec ts = { 0, 100 * 1000 * 1000 };
            nanosleep(&ts, NULL);
        }
    }
    if (fd < 0)
        die("shm_open");
    void *p = mmap(NULL, sizeof(gsb_shared_t), PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED)
        die("mmap");
    close(fd);
    g_shm = (gsb_shared_t *)p;
    for (int i = 0; i < 50 && g_shm->magic != GSB_MAGIC; i++) {
        struct timespec ts = { 0, 100 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
    if (g_shm->magic != GSB_MAGIC) {
        fprintf(stderr, "bad magic\n");
        exit(1);
    }
    return g_shm;
}

static int dir_find(uint32_t film_no, uint32_t *slot)
{
    for (int i = 0; i < GSB_DIR_CAP; i++) {
        if (g_shm->dir[i].film_no == film_no) {
            *slot = g_shm->dir[i].slot;
            return 0;
        }
    }
    return -1;
}

static void print_gray(const uint16_t *g)
{
    for (int i = 0; i < GSB_ROW_LEN; i++)
        printf("%s%u", i ? "," : "", g[i]);
}

int main(void)
{
    uint32_t cur_film = 0, cur_slot = 0;
    int have_film = 0;
    char line[1024];

    shm_attach();
    printf("READY inspect\n");
    fflush(stdout);

    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "FILM ", 5) == 0) {
            unsigned long film;
            uint32_t slot;
            const gsb_slot_t *s;

            if (sscanf(line + 5, "%lu", &film) != 1 || film == 0 ||
                film > 0x7fffffffUL) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (dir_find((uint32_t)film, &slot) < 0) {
                printf("ERR not-found film=%lu\n", film);
                goto out;
            }
            cur_film = (uint32_t)film;
            cur_slot = slot;
            have_film = 1;
            s = &g_shm->slots[slot];
            printf("OK UPPER film=%u slot=%u src=%u gray=", cur_film, cur_slot,
                   s->upper_film);
            print_gray(s->upper);
            printf("\n");
        } else if (strncmp(line, "STEP", 4) == 0) {
            const gsb_slot_t *s;

            if (!have_film) {
                printf("ERR not-held\n");
                goto out;
            }
            s = &g_shm->slots[cur_slot];
            printf("OK LOWER film=%u slot=%u src=%u gray=", cur_film, cur_slot,
                   s->lower_film);
            print_gray(s->lower);
            printf("\n");
            have_film = 0;
        } else if (strncmp(line, "DUMP", 4) == 0) {
            printf("OK DUMP");
            for (int i = 0; i < GSB_SLOTS; i++)
                printf(" s%du=%u s%dl=%u", i, g_shm->slots[i].upper_film, i,
                       g_shm->slots[i].lower_film);
            printf("\n");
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
