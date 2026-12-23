import json
import unittest

from ulte import inform

KEY = "174026603942e50e7b092b4682726273"


class InformCodec(unittest.TestCase):
    def test_roundtrip_gcm(self):
        pkt = inform.encode(b'{"a":1}', "74:ac:b9:aa:bb:01", KEY, gcm=True)
        self.assertEqual(pkt[:4], b"TNBU")
        _, _mac, flags, _, dver, length = inform.parse_header(pkt)
        self.assertEqual(flags, inform.FLAG_ENCRYPTED | inform.FLAG_GCM | inform.FLAG_ZLIB)
        self.assertEqual(dver, 1)
        self.assertEqual(length, len(pkt) - 40)
        self.assertEqual(inform.decode(pkt, KEY).payload, b'{"a":1}')

    def test_roundtrip_cbc(self):
        pkt = inform.encode(b"x" * 100, "74:ac:b9:aa:bb:01", KEY, gcm=False, compress=False)
        self.assertEqual(inform.decode(pkt, KEY).payload, b"x" * 100)

    def test_gcm_header_is_authenticated(self):
        pkt = bytearray(inform.encode(b"{}", "74:ac:b9:aa:bb:01", KEY))
        pkt[9] ^= 1  # flip a MAC bit
        with self.assertRaises(inform.InformError):
            inform.decode(bytes(pkt), KEY)

    def test_wrong_key(self):
        pkt = inform.encode(b"{}", "74:ac:b9:aa:bb:01", KEY)
        with self.assertRaises(inform.InformError):
            inform.decode(pkt, inform.DEFAULT_AUTHKEY)

    def test_controller_style_response(self):
        # Controller responses: flags=9 (encrypted+gcm), uncompressed.
        mac = inform.mac_bytes("74:ac:b9:aa:bb:01")
        iv = bytes(range(16))
        body = json.dumps({"_type": "noop", "interval": 10}).encode()
        hdr = inform._header(mac, 9, iv, len(body) + 16)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        pkt = hdr + AESGCM(bytes.fromhex(KEY)).encrypt(iv, body, hdr)
        self.assertEqual(json.loads(inform.decode(pkt, KEY).payload)["_type"], "noop")


class Auth(unittest.TestCase):
    def test_hash_roundtrip(self):
        from ulte import auth

        h = auth.hash_password("correct horse", iterations=1000)
        self.assertTrue(h.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(auth.verify_password("correct horse", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertFalse(auth.verify_password("x", "garbage"))

    def test_login_throttle(self):
        from ulte.auth import Sessions

        t = [0.0]
        s = Sessions(clock=lambda: t[0])
        for _ in range(4):
            s.failed("c")
        self.assertEqual(s.locked("c"), 0)
        s.failed("c")
        self.assertGreater(s.locked("c"), 0)
        t[0] += 61
        self.assertEqual(s.locked("c"), 0)
