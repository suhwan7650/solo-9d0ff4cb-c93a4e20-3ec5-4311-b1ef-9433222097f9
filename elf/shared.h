/*
 * shared.h - 试扫共享帧区布局（采集进程与验片进程共用）
 *
 * 共享内存中有一块片号目录和 GSB_SLOTS 个帧槽。
 * 采集进程每开始一张片，就把该片分配到下一个槽（轮转），
 * 并把 片号 -> 槽号 记入目录。验片进程按送验片号查目录，
 * 读该片"原来的槽"——即使槽内容已被后来的片部分覆写。
 *
 * 每个槽的上、下两行各自带"写入者片号"标签：
 * 覆写只动一行时，另一行的标签仍是旧片号，
 * 验片端据此判断每一行实读灰度属于哪张片。
 */
#ifndef GSB_SHARED_H
#define GSB_SHARED_H

#include <stdint.h>

#define GSB_SHM_NAME "gsb_trial_scan"
#define GSB_MAGIC 0x47534231u /* "GSB1" */
#define GSB_SLOTS 2           /* 共享帧槽数：采集进程轮转使用 */
#define GSB_ROW_LEN 8         /* 每行灰度采样点数 */
#define GSB_DIR_CAP 64        /* 片号目录容量 */

typedef struct {
    uint32_t film_no; /* 0 = 空项 */
    uint32_t slot;    /* 该片最初写入的槽号 */
} gsb_dir_entry_t;

typedef struct {
    uint32_t upper_film; /* 写入上行灰度的片号，0 = 尚未写 */
    uint32_t lower_film; /* 写入下行灰度的片号，0 = 尚未写 */
    uint16_t upper[GSB_ROW_LEN];
    uint16_t lower[GSB_ROW_LEN];
} gsb_slot_t;

typedef struct {
    uint32_t magic;
    uint32_t seq; /* 已开始的片数；第 n 片进槽 n % GSB_SLOTS */
    gsb_dir_entry_t dir[GSB_DIR_CAP];
    gsb_slot_t slots[GSB_SLOTS];
} gsb_shared_t;

#endif /* GSB_SHARED_H */
