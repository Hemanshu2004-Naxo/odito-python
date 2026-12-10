"""Run from python_workers/:  python -m unittest shared.test_test_db_guard"""
import unittest

from pymongo import MongoClient

import shared.test_db_guard as guard


class TestDbGuardTests(unittest.TestCase):
    def test_reasons(self):
        self.assertIn('dev database', guard.refusal_reason('odito_dev', ['localhost']))
        self.assertIn('not local', guard.refusal_reason('odito_test_x', ['cluster0.example.net']))
        self.assertIsNone(guard.refusal_reason('odito_test_x', ['localhost', '127.0.0.1']))

    def test_client_refuses_dev_db_without_connecting(self):
        client = MongoClient('mongodb://localhost:27017', connect=False, serverSelectionTimeoutMS=200)
        try:
            with self.assertRaises(guard.TestDbRefusedError):
                client['odito_dev']
            with self.assertRaises(guard.TestDbRefusedError):
                client.get_database('odito_dev')
            self.assertEqual(client['odito_test_guard'].name, 'odito_test_guard')
        finally:
            client.close()


if __name__ == '__main__':
    unittest.main()
