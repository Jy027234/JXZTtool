"""Exercise the Windows release signer with a disposable per-test user key."""

import base64
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "release_key.ps1"
PWSH = shutil.which("pwsh")
PREFIX = "ParseCore.Release.Test."


@unittest.skipUnless(sys.platform == "win32" and PWSH, "Windows CNG and pwsh required")
class ReleaseKeyTests(unittest.TestCase):
    def setUp(self):
        self.name = PREFIX + uuid4().hex
        self.command = [PWSH, "-NoLogo", "-NoProfile", "-NonInteractive"]

    def invoke(self, action, data=b"", *, success=True):
        proc = subprocess.run(
            [*self.command, "-File", str(SCRIPT), "-Action", action, "-KeyName", self.name],
            input=data, capture_output=True, timeout=30,
        )
        if not success:
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
            return
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))
        if action == "Init":
            self.addCleanup(self.delete_test_key)
        self.assertEqual(len(proc.stdout.splitlines()), 1)
        return base64.b64decode(proc.stdout.strip(), validate=True)

    def delete_test_key(self):
        self.assertRegex(self.name, r"^ParseCore\.Release\.Test\.[0-9a-f]{32}$")
        # Only a successfully created, randomly named test key is registered
        # for cleanup. Never use the release script's default key name here.
        code = r"""
        $ErrorActionPreference = 'Stop'
        $name = [Console]::ReadLine()
        if ($name -cnotmatch '^ParseCore\.Release\.Test\.[0-9a-f]{32}$') { throw 'Unexpected name' }
        $provider = [System.Security.Cryptography.CngProvider]::MicrosoftSoftwareKeyStorageProvider
        $key = [System.Security.Cryptography.CngKey]::Open($name, $provider)
        try {
            if ($key.IsMachineKey -or $key.KeyName -cne $name) { throw 'Wrong CNG key' }
            $ok = $key.ExportPolicy -eq [System.Security.Cryptography.CngExportPolicies]::None -and
                $key.KeyUsage -eq [System.Security.Cryptography.CngKeyUsages]::Signing
            $key.Delete()
        } finally {
            $key.Dispose()
        }
        if (-not $ok -or [System.Security.Cryptography.CngKey]::Exists($name, $provider)) {
            throw 'Key policy or cleanup failed'
        }
        """
        subprocess.run(
            [*self.command, "-Command", code], input=self.name.encode("ascii") + b"\n",
            check=True, timeout=30,
        )

    def test_user_key_lifecycle_and_der_signature(self):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        self.invoke("Public", success=False)
        spki = self.invoke("Init")
        self.invoke("Init", success=False)
        self.assertEqual(self.invoke("Public"), spki)
        public = serialization.load_der_public_key(spki)
        self.assertIsInstance(public, ec.EllipticCurvePublicKey)
        self.assertIsInstance(public.curve, ec.SECP256R1)
        self.assertEqual(
            public.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
            ),
            spki,
        )
        payload = bytes(range(256))
        signature = self.invoke("Sign", base64.b64encode(payload) + b"\n")
        public.verify(signature, payload, ec.ECDSA(hashes.SHA256()))
        with self.assertRaises(InvalidSignature):
            public.verify(signature, payload + b"!", ec.ECDSA(hashes.SHA256()))

    def test_sign_rejects_invalid_input(self):
        self.invoke("Init")
        for data in (b"", b"not-base64!\n", b"YQ==\nYg==\n"):
            with self.subTest(data=data):
                self.invoke("Sign", data, success=False)
