"""Exercise the matrix preview independently of the worker and the GPU runtime."""

from pathlib import Path
import subprocess
import sys
import unittest


TOOL = [sys.executable, '-B', Path(__file__).resolve().parents[1] / 'scripts/nccl-trial.py', 'matrix']


class PeerMatrix(unittest.TestCase):
    def test_one_bidirectional_exchange_per_rank(self):
        # The reverse direction is the inverse permutation, not another +1.
        for pattern, peers in [
                ('local', [1, 0]), ('local', [2, 3, 0, 1]),
                ('matched', [2, 3, 0, 1]), ('rotated', [3, 2, 1, 0]),
                ('rotated', [5, 6, 7, 4, 3, 0, 1, 2]),
                ('rotated', [9, 10, 11, 12, 13, 14, 15, 8, 7, 0, 1, 2, 3, 4, 5, 6]),
                ('matched', [8, 9, 10, 11, 12, 13, 14, 15, 0, 1, 2, 3, 4, 5, 6, 7])]:
            with self.subTest(pattern=pattern, world=len(peers)):
                matrix = subprocess.check_output([*TOOL, pattern, '--world', str(len(peers))], timeout=10)
                rows = [[int(n) for n in row.split()] for row in matrix.splitlines()]
                self.assertEqual(len(rows), len(peers))
                for row, peer in zip(rows, peers, strict=True):
                    self.assertEqual(len(row), len(peers))
                    self.assertEqual(sum(row), 16777216)
                    self.assertEqual(row[peer], 16777216)

    def test_invalid_or_ambiguous_geometry_emits_no_matrix(self):
        for pattern, world in [('local', '16'), ('local', '1'), ('matched', '2'), ('rotated', '6'),
                               ('rotated', '32'), ('private-input', '8')]:
            with self.subTest(pattern=pattern, world=world):
                result = subprocess.run([*TOOL, pattern, '--world', world], timeout=10, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b'')
                self.assertNotIn(b'private-input', result.stderr)


if __name__ == '__main__':
    unittest.main()
