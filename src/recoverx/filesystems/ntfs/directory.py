"""NTFS directory path reconstruction and parent reference traversal."""

from recoverx.filesystems.ntfs.mft_record import MftRecord

ROOT_RECORD_INDEX = 5


class NtfsPathResolver:
    """Reconstructs folder hierarchy by resolving parent record references up to Root."""

    def __init__(self) -> None:
        # Maps record_number -> (sequence_number, is_in_use, parent_idx, parent_seq, folder_name)
        self._dir_map: dict[int, tuple[int, bool, int, int, str]] = {}
        self._dir_map[ROOT_RECORD_INDEX] = (0, True, ROOT_RECORD_INDEX, 0, "")

    def register_record(self, record: MftRecord) -> None:
        """Register directory metadata for path reconstruction."""
        if not record.is_directory or not record.is_base_record:
            return

        fn = record.best_file_name
        if fn is None:
            return

        name = fn.name
        # Skip self/parent dots
        if name in (".", "..", ""):
            return

        self._dir_map[record.record_number] = (
            record.sequence_number,
            record.is_in_use,
            fn.parent_record_index,
            fn.parent_sequence_number,
            name,
        )

    def resolve_path(self, record: MftRecord) -> str:
        """Build the full hierarchical relative path for a file record.

        Validates parent sequence numbers to avoid linking files to reused MFT slots.
        """
        fn = record.best_file_name
        filename = fn.name if fn is not None else f"file_{record.record_number}"

        if fn is None:
            return filename

        parts: list[str] = [filename]
        curr_parent = fn.parent_record_index
        expected_seq = fn.parent_sequence_number
        visited: set[int] = {record.record_number}
        max_depth = 64

        while curr_parent != ROOT_RECORD_INDEX and len(parts) < max_depth:
            if curr_parent in visited:
                # Cycle detected
                parts.insert(0, f"[Cycle_{curr_parent}]")
                break

            visited.add(curr_parent)

            if curr_parent in self._dir_map:
                dir_seq, dir_in_use, next_parent, next_parent_seq, folder_name = self._dir_map[
                    curr_parent
                ]
                if expected_seq != 0 and dir_seq != 0:
                    seq_valid = (
                        dir_seq == expected_seq
                        if dir_in_use
                        else dir_seq in (expected_seq, expected_seq + 1)
                    )
                    if not seq_valid:
                        parts.insert(0, f"[LostDir_{curr_parent}]")
                        break

                if folder_name:
                    parts.insert(0, folder_name)
                curr_parent = next_parent
                expected_seq = next_parent_seq
            else:
                # Parent directory record is unlinked or lost
                parts.insert(0, f"[LostDir_{curr_parent}]")
                break

        return "/".join(parts)
