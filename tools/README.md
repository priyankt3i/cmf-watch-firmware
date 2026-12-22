# actfw — unpack, repack and verify the watch OTA file

`actfw.py` handles the firmware formats of the Actions Zephyr SDK
(<https://github.com/lvgl/lv_port_actions_technology>), as used by the CMF Watch
Pro 2 (board `jx402_01_3089c`, SoC ATS3089C). Python 3 standard library only.

```
python3 tools/actfw.py info    original.bin
python3 tools/actfw.py unpack  original.bin unpacked/
# ... change unpacked/TEMP/app.bin ...
python3 tools/actfw.py pack    unpacked/ patched.bin --version-name 1.00_test1
python3 tools/actfw.py verify  patched.bin --ref original.bin
```

- **unpack** writes every file in the package (LZMA chunks decompressed), the
  inner `TEMP/` package (`app.bin`, `sdfs.bin`, `ota.xml`), the GNSS ("AGPS")
  trailer and a `manifest.json` describing how to rebuild it.
- **pack** rebuilds the package. It recompresses with the same chunk sizes,
  updates `ota.xml` sizes and CRCs, and by default repairs the `ACTH` header
  checksums of `app.bin` (`--no-fix-app` to disable).
- **verify** checks every CRC, the `ota.xml` consistency, the inner package
  and the app header, exactly as the bootloader would (`app_image_check()` in
  `soc_boot_priv.c`). It also checks that the board name is right and, with
  `--ref`, that no partition grew beyond the stock size.
- **fix-app** recomputes the `ACTH` checksums of a bare `app.bin`.

Unpacking and repacking the stock file gives a byte-identical copy
(crc32 `652d7053`), which shows the format is fully understood.

## Format summary

```
AOTA header (0x400)          magic, header CRC, version area (version name/code, board name)
  directory (32-byte entries) name, offset, length, CRC32
  ota.xml
  res.bin, fonts.bin, res_e.bin, sdfs_k.bin    "LZMA" chunked (32 KiB blocks)
  TEMP.bin                                     "LZMA" chunked (2 MiB blocks) inner AOTA:
      ota.xml, app.bin, sdfs.bin
AGPS trailer (1,242,696 bytes)  GNSS chip firmware, passed through untouched

app.bin = ACTH header (0x200) + Cortex-M33 image linked at 0x10000000
  img_chksum = 0xFFFFFFFF - sum32(body), hdr_chksum = 0xFFFFFFFF - sum32(header)
  flags = 0, no TLV: the stock image is not signed
```

# libmatch — name the functions in the stripped stock image

The stock `app.bin` is stripped, but it links the SDK's prebuilt libraries
unchanged. `libmatch.py` finds each library function in the image (masking the
bytes relocations patch), then follows the matched functions' calls and
literal pools to name more, including application functions the libraries
call. The result is a plain symbol file for `leopard_emu.py --syms`.

```
python3 tools/libmatch.py unpacked/TEMP/app.bin \
    $SDK/zephyr/lib/*.a $SDK/framework/*/lib*.a ... -o stock.syms
```

Against the stock image and the SDK's libraries it recovers about 1,700 names.
Needs `pyelftools`.
