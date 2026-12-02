from __future__ import annotations
import io, json, subprocess, tarfile, tempfile, unittest
from pathlib import Path
from freetalon.screening.heldout_distribution import check_pinned_head
from freetalon.screening.pinned_head_delivery import BUNDLE_NAME, MANIFEST_NAME, build_package, deliver_package, verify_package

def git(repo, *args):
    subprocess.run(["git","-C",str(repo),"-c","user.name=t","-c","user.email=t@t",*args], check=True, capture_output=True, text=True)
def make_repo(path, n=2):
    path.mkdir(parents=True)
    subprocess.run(["git","-C",str(path),"init","-q"], check=True)
    shas=[]
    for i in range(n):
        (path/f"f{i}.txt").write_text(f"content {i}\n")
        git(path,"add","."); git(path,"commit","-q","-m",f"c{i}")
        shas.append(subprocess.run(["git","-C",str(path),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip())
    return shas

class PinnedHeadDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.td=tempfile.TemporaryDirectory(); self.root=Path(self.td.name)
        self.src=self.root/"src"; self.shas=make_repo(self.src,2)
        self.tgt=self.root/"tgt"; self.tgt.mkdir()
        subprocess.run(["git","-C",str(self.tgt),"init","-q"], check=True)
        subprocess.run(["git","-C",str(self.tgt),"fetch","-q",str(self.src),f"{self.shas[0]}:refs/heads/main"], check=True, capture_output=True)
        git(self.tgt,"checkout","-q","main")
        self.pkg=self.root/"pkg.tar.gz"; build_package(self.src, self.shas[1], self.pkg)
    def tearDown(self): self.td.cleanup()
    def test_check_head_fails_before_and_passes_after(self):
        with self.assertRaises(ValueError): check_pinned_head(self.tgt, self.shas[1])
        self.assertEqual(deliver_package(self.pkg, self.tgt), self.shas[1])
        self.assertEqual(check_pinned_head(self.tgt, self.shas[1]), self.shas[1])
    def test_delivery_to_fresh_repo(self):
        fresh=self.root/"fresh"
        self.assertEqual(deliver_package(self.pkg, fresh, create=True), self.shas[1])
        self.assertEqual(check_pinned_head(fresh, self.shas[1]), self.shas[1])
    def test_sha_mismatch_rejected(self):
        with self.assertRaises(ValueError): deliver_package(self.pkg, self.tgt, expected_head="0"*40)
        with self.assertRaises(ValueError): check_pinned_head(self.tgt, self.shas[1])
    def test_tampered_bundle_rejected(self):
        with tarfile.open(self.pkg,"r:gz") as tar:
            manifest=tar.extractfile(MANIFEST_NAME).read(); bundle=bytearray(tar.extractfile(BUNDLE_NAME).read())
        bundle[-10:]=b"X"*10; bad=self.root/"bad.tar.gz"
        with tarfile.open(bad,"w:gz") as tar:
            for name,data in [(MANIFEST_NAME,manifest),(BUNDLE_NAME,bytes(bundle))]:
                info=tarfile.TarInfo(name); info.size=len(data); tar.addfile(info, io.BytesIO(data))
        with self.assertRaises(ValueError): verify_package(bad)
        with self.assertRaises(ValueError): deliver_package(bad, self.tgt)
    def test_tampered_manifest_rejected(self):
        m=verify_package(self.pkg); m2=dict(m); m2["pinned_head"]="0"*40
        with tarfile.open(self.pkg,"r:gz") as tar: bundle=tar.extractfile(BUNDLE_NAME).read()
        bad=self.root/"bad2.tar.gz"
        with tarfile.open(bad,"w:gz") as tar:
            for name,data in [(MANIFEST_NAME,json.dumps(m2).encode()),(BUNDLE_NAME,bundle)]:
                info=tarfile.TarInfo(name); info.size=len(data); tar.addfile(info, io.BytesIO(data))
        with self.assertRaises(ValueError): verify_package(bad)
    def test_delivery_does_not_move_head_or_branch(self):
        before=subprocess.run(["git","-C",str(self.tgt),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip()
        deliver_package(self.pkg, self.tgt)
        after=subprocess.run(["git","-C",str(self.tgt),"rev-parse","HEAD"],capture_output=True,text=True,check=True).stdout.strip()
        self.assertEqual(before, self.shas[0]); self.assertEqual(after, self.shas[0])

if __name__=="__main__": unittest.main()
