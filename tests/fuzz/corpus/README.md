# Fuzz Corpus & Regression Seeds

Deterministic minimal seed structures exercised by `tests/fuzz/test_structure_mutation_fuzz.py`:
- `mbr_gpt.bin` — Protective MBR + valid GPT header and partition entry array
- `fat16_mini.bin` — Minimal FAT16 BPB, FAT, and root directory entries
- `exfat_mini.bin` — Minimal exFAT boot region and bitmap/directory entry set
- `ntfs_mini.bin` — Minimal NTFS boot sector + MFT record 0 & sample resident record
- `sample_jpeg.bin` — Minimal JPEG SOI..EOI stream
- `sample_png.bin` — Minimal PNG IHDR..IEND stream
- `sample_pdf.bin` — Minimal PDF `%PDF-1.4`..`%%EOF` stream
- `sample_zip.bin` — Minimal ZIP local header + central directory + EOCD
- `sample_mp4.bin` — Minimal ISOBMFF `ftyp` + `moov` + `mdat` box sequence
- `sample_7z.bin` — Minimal 7-Zip signature header + StartHeaderCRC + NextHeaderCRC stream

Any crashing seed discovered by nightly fuzzing must be added here as a permanent regression case.
