"""文件传输清单与接收方共享的固定协议，不加载私有接收实现。"""

# 分片接收与全量核实的共同等待预算；续传在此窗口后才可重新认领。
UPLOAD_LONG_REQUEST_SECONDS = 300.0


def upload_chunk_size(size: int) -> int:
    # 固定 Copyparty 1.20.28 up2k_chunksize；浏览器按相同规则生成内容清单。
    chunk, step = 1024 * 1024, 512 * 1024
    while True:
        for multiplier in (1, 2):
            count = (size + chunk - 1) // chunk
            if count <= 256 or (chunk >= 32 * 1024 * 1024 and count <= 4096):
                return chunk
            chunk += step
            step *= multiplier
