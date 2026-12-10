import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from backend import main


class UserManagementTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "users.db"
        with self.database() as connection:
            connection.execute("""
                CREATE TABLE users (
                    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            connection.executemany("""
                INSERT INTO users (username, password_hash, role)
                VALUES (?, ?, ?)
            """, [
                ("adminuser", main.hash_password("admin password 123"), "admin"),
                ("pickeruser", main.hash_password("picker password 123"), "picker"),
            ])
        self.connection_patch = patch.object(
            main, "get_connection", side_effect=self.database
        )
        self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def connect(self):
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def database(self):
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def test_admin_can_edit_user_and_reset_password_without_exposing_hash(self):
        main.active_sessions["picker-session"] = {
            "user_id": 2,
            "expires_at": 9999999999,
        }

        updated = main.update_user(
            2,
            main.UpdateUserRequest(
                username="picker-renamed",
                role="stock_filler",
                password="a new password 123",
            ),
            user={"user_id": 1, "role": "admin"},
        )

        self.assertEqual(updated["username"], "picker-renamed")
        self.assertEqual(updated["role"], "stock_filler")
        self.assertNotIn("password_hash", updated)
        self.assertNotIn("picker-session", main.active_sessions)
        with self.database() as connection:
            stored_hash = connection.execute(
                "SELECT password_hash FROM users WHERE user_id = 2"
            ).fetchone()["password_hash"]
        self.assertTrue(main.verify_password("a new password 123", stored_hash))
        self.assertFalse(main.verify_password("picker password 123", stored_hash))

    def test_admin_user_list_never_returns_password_hashes(self):
        result = main.get_users(user={"user_id": 1, "role": "admin"})

        self.assertEqual(len(result["users"]), 2)
        self.assertTrue(all("password_hash" not in user for user in result["users"]))

    def test_duplicate_username_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            main.update_user(
                2,
                main.UpdateUserRequest(username="adminuser"),
                user={"user_id": 1, "role": "admin"},
            )

        self.assertEqual(error.exception.status_code, 409)

    def test_admin_cannot_remove_own_admin_role(self):
        with self.assertRaises(HTTPException) as error:
            main.update_user(
                1,
                main.UpdateUserRequest(role="picker"),
                user={"user_id": 1, "role": "admin"},
            )

        self.assertEqual(error.exception.status_code, 400)

    def test_picking_endpoints_are_picker_only(self):
        routes = {
            route.path: route
            for route in main.app.routes
            if hasattr(route, "dependant")
        }
        admin = {"user_id": 1, "role": "admin"}
        picker = {"user_id": 2, "role": "picker"}

        for path in ("/scan", "/pick", "/orders/{order_id}"):
            role_check = routes[path].dependant.dependencies[0].call
            with self.subTest(path=path):
                with self.assertRaises(HTTPException) as error:
                    role_check(user=admin)
                self.assertEqual(error.exception.status_code, 403)
                self.assertEqual(role_check(user=picker), picker)

        create_order_check = routes["/orders"].dependant.dependencies[0].call
        self.assertEqual(create_order_check(user=admin), admin)
