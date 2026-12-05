"""Offline fault-injection contracts for customer review recovery."""
import hashlib
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from portal import cli, store
from portal.stripe_live import PaymentNotVerified


class RecoveryContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / 'orders.sqlite3'
        self.source = self.root / 'source.csv'
        self.source.write_bytes(b'lead_id,inquiry_at\nA,2026-01-01T00:00:00Z\n')
        self.source.chmod(0o600)
        self.out = self.root / 'reports'
        self.receipt = {'session_id': 'cs_live_12345678', 'intent_id': 'pi_12345678',
                        'charge_id': 'ch_12345678', 'amount_cents': 49700, 'livemode': True}
        with closing(store.connect(self.db_path)) as db:
            self.order = store.create_order(db, company='Fixture', contact_name='Buyer',
                                            contact_email='buyer@example.invalid', problem='Review')
            store.mark_paid(db, self.order, self.receipt)
            store.mark_authorized(db, self.order)
        payment = patch.object(cli, 'verify_paid_session', return_value=self.receipt)
        self.payment = payment.start()
        self.addCleanup(payment.stop)
        engine = patch('fulfillment.callback_review.review_csv', side_effect=self.generate)
        self.engine = engine.start()
        self.addCleanup(engine.stop)

    @staticmethod
    def generate(source, output, as_of):
        data = b'lead_id,review_priority\nA,VERIFY_DATA\n'
        output.write_bytes(data)
        output.chmod(0o600)
        manifest = {'input_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
                    'output_sha256': hashlib.sha256(data).hexdigest(), 'output_row_count': 1}
        path = Path(str(output) + '.manifest.json')
        path.write_text(json.dumps(manifest), encoding='utf-8')
        path.chmod(0o600)
        return manifest

    def run_review(self):
        return cli.run_review(self.db_path, self.order, self.source, self.out)

    def row(self):
        with closing(store.connect(self.db_path)) as db:
            return dict(store.get_order(db, self.order))

    def test_interrupted_database_write_is_retryable(self):
        with patch.object(store, 'mark_review_ready', side_effect=OSError('injected failure')):
            with self.assertRaises(OSError):
                self.run_review()
        self.assertEqual(self.row()['state'], 'paid')
        orphan = next(self.out.iterdir())
        result = self.run_review()
        self.assertNotEqual(Path(result['review_path']).parent, orphan)
        self.assertEqual(self.row()['output_path'], result['review_path'])
        self.assertTrue(orphan.is_dir())
        self.assertFalse(result['automated_delivery'])

    def test_unknown_commit_outcome_preserves_committed_report(self):
        original = store.mark_review_ready
        def commit_then_error(*args):
            original(*args)
            raise OSError('injected after commit')
        with patch.object(store, 'mark_review_ready', side_effect=commit_then_error):
            with self.assertRaises(OSError):
                self.run_review()
        row = self.row()
        self.assertEqual(row['state'], 'review_ready')
        self.assertTrue(Path(row['output_path']).is_file())
        with self.assertRaises(ValueError):
            self.run_review()
        self.assertEqual(self.row()['output_path'], row['output_path'])

    def test_generation_failure_cleans_own_attempt(self):
        def partial(source, output, as_of):
            self.generate(source, output, as_of)
            raise RuntimeError('injected generation failure')
        self.engine.side_effect = partial
        with self.assertRaises(RuntimeError):
            self.run_review()
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.row()['state'], 'paid')
        self.engine.side_effect = self.generate
        self.run_review()

    def test_manifest_mismatch_rejected(self):
        def bad_manifest(source, output, as_of):
            m = self.generate(source, output, as_of)
            Path(str(output) + '.manifest.json').write_text('{}')
            return m
        self.engine.side_effect = bad_manifest
        with self.assertRaisesRegex(ValueError, 'checksum_mismatch'):
            self.run_review()
        self.assertEqual(self.row()['state'], 'paid')
        self.assertEqual(list(self.out.iterdir()), [])

    def test_payment_binding_mismatch_blocks_generation(self):
        self.payment.return_value = dict(self.receipt, charge_id='ch_other123')
        with self.assertRaisesRegex(ValueError, 'binding_mismatch'):
            self.run_review()
        self.engine.assert_not_called()

    def test_payment_unavailable_blocks_generation(self):
        self.payment.side_effect = PaymentNotVerified('unavailable')
        with self.assertRaises(PaymentNotVerified):
            self.run_review()
        self.engine.assert_not_called()

    def test_missing_authorization_blocks_generation(self):
        with closing(store.connect(self.db_path)) as db:
            db.execute('UPDATE orders SET authorized_at=NULL WHERE order_id=?', (self.order,))
        with self.assertRaises(ValueError):
            self.run_review()
        self.payment.assert_not_called()
        self.engine.assert_not_called()

    def test_concurrent_attempts_cannot_overwrite_winner(self):
        barrier = Barrier(2)
        def synchronized(source, output, as_of):
            manifest = self.generate(source, output, as_of)
            barrier.wait(timeout=5)
            return manifest
        self.engine.side_effect = synchronized
        self.out.mkdir(mode=0o700)
        def attempt():
            try:
                return self.run_review()
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.row()['output_path'], winners[0]['review_path'])
        self.assertTrue(Path(winners[0]['review_path']).exists())
        self.assertEqual(len(list(self.out.iterdir())), 2)

    def test_legacy_artifacts_are_not_overwritten(self):
        self.out.mkdir(mode=0o700)
        legacy = self.out / (self.order + '-review.csv')
        legacy.write_bytes(b'legacy')
        result = self.run_review()
        self.assertEqual(legacy.read_bytes(), b'legacy')
        self.assertNotEqual(Path(result['review_path']), legacy)
        if os.name == 'posix':
            self.assertEqual(Path(result['review_path']).parent.stat().st_mode & 0o777, 0o700)


if __name__ == '__main__':
    unittest.main()
