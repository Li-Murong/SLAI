import hashlib
import hmac
import secrets


class PBKDF2Passwords:
    iterations = 600_000

    def hash(self, password):
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), self.iterations).hex()
        return f"pbkdf2_sha256${self.iterations}${salt}${digest}"

    def verify(self, password, encoded):
        try:
            algorithm, rounds, salt, expected = encoded.split("$")
            if algorithm != "pbkdf2_sha256" or not 100_000 <= int(rounds) <= 2_000_000:
                return False
            actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError):
            return False
