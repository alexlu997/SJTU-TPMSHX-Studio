"""Launch a copy of the desktop in its own marked lab."""
import os
from pathlib import Path
from uuid import uuid4


class Lab:
    @classmethod
    def create(cls, output, label):
        nonce = uuid4().hex
        root = output / 'sandbox' / f'{label} {nonce[:8]}'
        root.mkdir(parents=True)
        (root / '.tm1-lab').write_text(nonce, encoding='ascii')
        for name in ('files', 'temp', 'local', 'roaming'):
            (root / name).mkdir()
        return cls(root / 'app')

    def __init__(self, app_root):
        self.app = Path(app_root).absolute()
        self.root = self.app.parent
        assert self.app.name in ('app', 'app-2') and self.root.parent.name == 'sandbox'
        nonce = (self.root / '.tm1-lab').read_text(encoding='ascii')
        assert len(nonce) == 32 and nonce.isalnum()
        self.workspace = self.root / 'data'
        self.v1 = self.workspace / 'v1'
        self.files = self.root / 'files'
        self.identity = nonce[:16]
        self.command = [self.app / 'TM1.exe', '--test-workspace', self.workspace]
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {
            'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'USERNAME', 'USERPROFILE', 'COMSPEC',
            'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMDATA', 'NUMBER_OF_PROCESSORS'}}
        self.env.update(PATH=os.environ['SYSTEMROOT'] + r'\System32', TM1_DESKTOP_TEST_NONCE=nonce,
                        LOCALAPPDATA=str(self.root / 'local'), APPDATA=str(self.root / 'roaming'),
                        TEMP=str(self.root / 'temp'), TMP=str(self.root / 'temp'))

    def check(self, response):
        assert (response['workspace_mode'], response['workspace_id']) == ('test', self.identity)
        assert not (self.root / 'local/TM1-Next').exists()
