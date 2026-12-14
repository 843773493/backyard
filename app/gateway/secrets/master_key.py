"""主密钥只保存在目标侧受保护目录，不根据已有密文重新生成。"""

from pathlib import Path

from app.core.filesystem import atomic_write_private, open_private_file


def master_key(path: Path, *, create: bool) -> bytes:
    try:
        stream = open_private_file(path)
    except FileNotFoundError:
        if not create:
            raise RuntimeError("命名密钥库的主密钥缺失，请恢复原主密钥；不能重新生成") from None
        from app.runtime.secret_cipher import Fernet

        key = Fernet.generate_key()
        try:
            atomic_write_private(path, key, inherit=True, exclusive=True)
        except FileExistsError:
            stream = open_private_file(path)
        else:
            return key
    with stream:
        return stream.read()
