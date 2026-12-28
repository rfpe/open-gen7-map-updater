# Protocol and reverse-engineering notes (Mazda Update Toolbox 2.1.1)

Notes for interoperability only; Mazda's program and its decompiled source are not part of this repository. The keys are in `gen7map/mazda_keys.py`; see the "Keys" section.

## Key files
| File | What it has |
|---|---|
| `mapUpdate/common.cs` | URLs, CID, `CidHash`, `getKey` (x-api-key), writing `m7g.vlf`/`m7g.par` |
| `mapUpdate/Api.cs` | Legacy API (`api.update-mapnavi.com/MapManage/*`), `GetCid` (WMI + RdCIDinfo.dll), `SUM` |
| `mapUpdate/Api7g.cs` | 7G API: auth, info, security (VLF), confirm, restore, GetSdInfo (PAR) |
| `mapUpdate/frm007MapInfo.cs` | Authentication flow and version choice |
| `mapUpdate/frm010MapUpdate.cs` | Backup → download → erase SD → extract 7z onto the SD → check MD5 → PAR/VLF |
| `mapUpdate.Json/*.cs` | JSON request/response models |

## Identifying the SD
- CID = the 16 bytes of the card's CID register (via `RdCIDinfo.dll`, access to `\\.\PhysicalDriveN`).
- Bytes 3..7 (product name) must start with `7G` (`N`,`EN`,`O`,`C`,`A`,`NK`) or `m3` (`e`,`n`,`a`) → it is a Mazda map SD.
- `Cid` = upper-case hex of the 16 bytes. `CidHash = MD5(st + Cid)` (st in `common.cs:677`).
  This hash is the folder name in `C:\MazdaMapdata\MapUpdateGlobalAdv\` and the 1st field of `progres.csv`
  → **validation test on Linux**: read `/sys/block/mmcblk0/device/cid`, compute and compare.
- In auth, the last byte of the CID (CRC) is zeroed.

## 7G flow
1. Reads from the SD: `MAP/m7g.lcf` (+B/C), `MAP/m7g.vlf` (+B/C), `MAP/map/baseversion.properties` (current version).
2. `POST /global-{AREA}-prod/v3/cars/auth` with `{lcf(b64), hash=md5(lcf), cid_salt(b64 of 16 random chars), cid_hash=md5(salt+zeroed cid)}` → `token`.
3. `GET .../v3/cars/info?token&ver=v2.1` → update deadlines.
4. `GET MapManage/GetSdInfo?cid=CidHash` (XML) → `BLOB` = content of `m7g.par` + `BLOBHASH`.
5. If the SD has `m7g.vlf`: `POST .../security/confirm`.
6. `mapInfo.xml` (GetMapInfo) → versions, `DOWNLOAD_URL` (cdn), `.lst` with the MD5 of every file.
7. `GET .../v3/cars/security?token&map_ver` → new VLF (b64) + hash.
8. Download `EUxxQ…_1.7z.001..N` from the CDN, MD5 of each part vs the XML.
9. Deletes the old map on the SD (keeps lcf/vlf/par/ver/baseversion), extracts the 7z straight onto the SD.
   7z password = `EncodeByte(bData, SUM)`; SUM comes from the server (`Api.cs:46`).
10. Checks the MD5 of every file on the SD; writes `MAP/m7g.par` (if missing) and **`MAP/m7g.vlf`** (copy guard).
- Every call carries the `x-api-key` header (`common.getKey`, per area).

## Linux port: critical points
- **CID**: only reliable with a native SD reader (mmc/sdhci): `/sys/block/mmcblk*/device/cid`. USB readers
  usually don't expose the CID (the DLL uses vendor commands; see below, `sm_cid.py` reimplements them).
- The rest is portable: requests, xml, 7z, hashlib, copying files on FAT32.
- Validate the CID against the `CidHash` before any write to the SD; test read-only/query first.

## RdCIDinfo.dll (disassembled with capstone)
Signature: `int RdCIDinfo(uint disk, byte[128] cid, uint[1] b, byte[32] c, int d)`. The app uses d=0 and disk = drive letter index (D=4).
1. Opens `\\.\D:` and gets the physical disk number (`IOCTL_STORAGE_GET_DEVICE_NUMBER` 0x2D1080, `IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS` 0x560000).
2. **Locks and dismounts the volume** (`FSCTL_LOCK_VOLUME` 0x90018, `FSCTL_DISMOUNT_VOLUME` 0x90020); Windows remounts it by itself afterwards.
3. Opens `\\.\PhysicalDriveN` for reading and writing, which **requires administrator**.
4. "Knock" of the **Silicon Motion (SM26xx/SM27xx)** vendor protocol: reads 512 B sectors at offsets
   0x15400, 0x1540000, 0xAA00, 0xAA0000, 0xAB5400 (in this order). The one that answers is the **SD card's own
   controller** (SM2683/2685/2702/2705/2706/2707 are SD card controllers), not the reader. That is why the
   protocol works on any reader, even a USB one. In vendor mode the card returns the
   "SM2…" signature, which maps to 7 variants. Up to 3 attempts; without a signature it returns -8
   **without writing anything**.
5. Only after the signature is confirmed: writes a command sector at offset 0xAB5400 (LBA 0x55AA). In vendor
   mode the card's controller interprets this write as a command. **If vendor mode were not active, this write
   would land on the data of LBA 0x55AA**, which is why checking the signature first is mandatory. Then it
   reads LBA 0x55AA, where the answer with the CID comes: 16 bytes straight (variants 1–5) or
   reversed (6–7).
- Built-in readers handled by an MMC driver on Linux show up as `/dev/mmcblkN`, with the CID in sysfs.
- Codes: 1 ok, -1 device number, -2 command, -3 volume, -5 PhysicalDrive (admin), -6 lock, -7 dismount, -8 non-SM reader.
- Consequences for the port:
  - **Native reader on Linux** (`/dev/mmcblk*`): the CID comes from sysfs, with none of this.
  - **Generic USB reader on Linux** (`/dev/sdX`): the same protocol can be reimplemented (O_DIRECT, root).
    It is risky: the code writes to the raw device and may only write after confirming the "SM" signature,
    exactly like the DLL. Prefer sysfs when available.

## sm_cid.py: reimplementation of RdCIDinfo.dll
- 7GEN cards seen so far: **SM2707** controller. The knock answer is `SM2707 VendorCMD`, **variant 6**.
- Variant 6 (0x10002306): knock → checks `SM270[57]` in resp[0:6] → zeroed sector with `0E 01` in bytes 0–1,
  written at 0xAB5400 → reads LBA 0x55AA → CID = resp[15..0] (reversed); the DLL recomputes byte 15 (CRC7).
- The DLL does **not recheck** the signature before writing in variant 6 (the flag at ebp-0x218 comes from detection);
  sm_cid.py requires the signature in the knock immediately before the write.
- Variants 1–3: command `xx 0A .. 01` (byte 1 = 0x0A, byte 11 = 0x01), CID straight and original CRC.
  Variants 4, 5 and 7 have not been decoded yet and sm_cid.py refuses them.
- The 32-bit DLL is not needed.

## Learned on Linux

### Packages (`EUxxQ…_1.7z.NNN`)
- **The 7z headers are not encrypted**: `7z l` lists all files even with a wrong password (rc 0). A listing
  proves nothing about the password.
- **The archive is solid** (26Q2: 8 solid blocks). Testing one file decodes its block from the start, so
  `check_archive_password` tests the *first file of the first block*: 0.1 s, rc 2 with a wrong password.
- A full `7z t` of 16 GB takes ~7 min and adds no safety: the parts are checked against the MD5 Mazda
  publishes, and every extracted file against the official `.lst` before the card is touched. It used to run
  twice per update (download `--check 7z` and again in `update`); now `--check password` is the default.
- 26Q2042003: 155 parts, 16.18 GB, 99,901 files in the `.lst`, ~20.1 GB on the card.

### Server
- Right after a release, Mazda's backend gets overloaded: HTTP 500 `Error in getCidPropertyPromise` on `info`,
  and on `auth` `result_code=2999` with `DynamoDB ... ProvisionedThroughputExceededException`. It is not the
  card or the license: the same requests worked minutes before and after. `ServerBusy` + `retry_busy`
  (30 s, 90 s) handle it; in practice `auth` passed on the 2nd try and `info` on the 3rd.
- `/security` issues a new license on **every** call: never retried, and the result is saved at once in
  `<data dir>/licenses/<cid_hash>/<version>/` and reused by a retry.
- `security/confirm` with a VLF of another map version answers `result_code=9309 VLF MapVersion Unmatch Error`
  (harmless query). A test card carries the real card's identity with an old license: it is never confirmed.
- One server round per run: the workflow's `prepare` session is reused by the download and the update
  (`Session.adopt`); the real card only adds a fresh `auth` right before `/security`.

### Linux
- `sudo` and `pkexec` set `HOME=/root` on Ubuntu: `use_invoking_user_home()` points it back to the caller
  (`SUDO_UID`/`PKEXEC_UID`); the files are handed back by `Ops.give_back`.
- `sudo` cannot ask for a password without a terminal: use `pkexec` (GUI prompt) or a normal
  terminal.
- **USB readers do not expose the CID in sysfs**: the image then has no `device_cid` and the write identifies
  the card by size + FAT32 volume serial number only (no `--no-cid` needed). On the internal reader
  (`/dev/mmcblk*`) the CID is checked too.
- **sysfs reports the CID's last byte (CRC7) as `01`**, not the card's value
  (`/sys/block/mmcblk0/device/cid`). The CidHash is an MD5 over all 16 bytes, so the raw sysfs value gives
  a wrong CidHash (auth still works, since it zeroes that byte, which hides the error). `cid_from_sysfs`
  recomputes the CRC7, as the official DLL does.
- **Card layout:** FAT32, 32 KiB clusters, partition at 4 MiB, about 20 GB in use.
- `sm_cid.py read` **writes** a command sector (LBA 0x55AA); only `probe` and `verify` are read-only.
- GNOME automount mounts FAT32 read-write, and the kernel then sets the FAT dirty flag (a write). For read-only
  sessions with a Mazda card: `gsettings set org.gnome.desktop.media-handling automount false` before
  inserting it, `true` after removing it.
- A FAT32 card can be mounted read-only without root for checks: `udisksctl mount -b /dev/sdX1 -o ro`.
- Image mode unmounts the card at the backup; anything that still needs the mount point (as the test-card
  download did) must run before or reuse what `prepare` read.

## Keys: what they are, where they live and how to re-extract them (read this when a new app comes out)
The official app embeds four constants. They are the same for every user and live in `gen7map/mazda_keys.py`:

| Constant (mazda_keys) | Field in the .exe (class.field) | Use |
|---|---|---|
| `CID_SALT` | `common.st` (string) | `CidHash = MD5(CID_SALT + CID in upper-case hex)` |
| `TMI_KEY_ENC` | `common.bDataTmiProd` (byte[48]) | MapManage `x-api-key` (api.update-mapnavi.com) |
| `AREA_KEY_ENC` | `common.DicAreabDataProd` (Dictionary eu/us/adr → byte[48]) | 7G API `x-api-key` per area |
| `ARCHIVE_PW_ENC` | `frm010MapUpdate.bData` (byte[16]) | password of the map `.7z` packages |

The last three are **encrypted** with DES-CBC (PKCS7), and the key and IV are the `SUM`. The server returns the
`SUM` in `GetToolVersion`, a call that needs no API key, on every run. So the `.exe` alone does not reveal
the keys, and Mazda can change them in two ways: releasing a new app with other bytes, or changing the `SUM`
on the server. The `...Pp` (pre-production) variants exist in the `.exe` and are ignored.

### Signs that re-extraction is needed
- The port warns: `WARNING: Mazda published app X; the embedded keys are from Y`. `GetToolVersion` reports
  the current official version.
- 403 or "Forbidden" answers from the API, or a key that does not decrypt to text (the `SUM` changed).
- "the package password does not work" (`check_archive_password`) on a freshly downloaded package.

### How to re-extract, on Linux and without extra tools
1. Download the new Mazda Update Toolbox installer (Mazda's map update site) and take
   `MapUpdateGlobalAdv.exe` out of it. If it is a `.zip`: `unzip`; if `.msi`: `msiextract` (package `msitools`) or
   `7z x`; if it is an installer `.exe`: `7z x` usually opens it.
2. Run `python3 tools/extract_keys_from_exe.py MapUpdateGlobalAdv.exe --check --write`.
   - The script reads the .NET metadata (ECMA-335) and the IL and finds each constant **by field name**, through the
     patterns `ldc.i4 N; newarr; dup; ldtoken <RVA field>; call InitializeArray; stsfld/stfld <field>`,
     `ldstr; stsfld` and `ldstr "eu"; <array>; callvirt Add` (dictionary).
   - `--check` asks the server for the `SUM` and checks that the 5 keys decrypt to text; only then does it write.
3. Run the tests (`python3 run_tests.py`) and a `gen7-map check` on the card. Then commit
   the new `gen7map/mazda_keys.py`.

### If the extractor fails ("common.bDataTmiProd not found")
Mazda renamed or reshaped the constants. In that case:
1. Decompile the `.exe`: `ilspycmd` needs the .NET SDK (`dotnet tool install -g ilspycmd`) and runs on Linux;
   ILSpy/AvaloniaILSpy has a GUI.
2. Search `common.cs` for the use of `x-api-key` (the method that builds the headers, near `URL_VLF`) and
   for `DecodeKey` and DES: the field passed to the decryption is the new key. For the package password,
   look in `frm010MapUpdate` for `SetPassword`/`SevenZipExtractor` and see where the password comes from.
3. Adjust `WANT` in `gen7map/extract_keys.py` (class, field) and run it again.

### Other parts that may change in a new version (where to look)
- **URLs/endpoints:** `common.cs` (`URL_ADDR_7G`, `URL_VLF`, MapManage) → constants at the top of
  `gen7map/core.py`.
- **MapManage parameters** (`senderType`, `senderType2=21`): `Api.cs`.
- **Format of `.lst`/mapInfo.xml:** `common.cs` (`getDicMapFileInfoCheckSum7G`, `getNewOrLimitDateMapNode7GOV`).
- **Reading the CID:** only if a new DLL comes. Disassemble it with capstone, as described in RdCIDinfo.dll above;
  `sm_cid.py` covers variants 1, 2, 3 and 6.
