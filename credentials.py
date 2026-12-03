"""Store the DeepSeek key with Windows current-user data protection."""

import os
from pathlib import Path
from tempfile import mkstemp


def load_key(path):
    try:
        encrypted = path.read_bytes()
    except FileNotFoundError:
        return ""
    import pywintypes
    import win32crypt

    try:
        _, plaintext = win32crypt.CryptUnprotectData(encrypted, None, None, None, 1)
        return plaintext.decode("utf-8")
    except (pywintypes.error, UnicodeError) as exc:
        raise ValueError("已保存的密钥无法解密，请重新设置。") from exc


def save_key(path, value):
    if not value:
        path.unlink(missing_ok=True)
        return
    import pywintypes
    import win32crypt

    try:
        encrypted = win32crypt.CryptProtectData(value.encode("utf-8"), "InvoiceAudit/DeepSeek",
                                                None, None, None, 1)
    except pywintypes.error as exc:
        raise ValueError("Windows 未能加密密钥。") from exc
    fd, name = mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as temp:
            temp.write(encrypted)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
