"""Run with python3 prototype/test_playlists.py. Synthetic data only."""
import unittest
from playlists import preview, RULES


def song(fid, **kw):
    return dict(dict(fileId=fid, recordingId="rec"+fid, title="Titre "+fid,
                     artist="Artiste "+fid, durationMs=180000, playable=True,
                     genres=["pop"], originalYear=2025, energy=60), **kw)


def draft(tracks, name="Pop actuelle", profiles=None, **kw):
    if profiles is None:
        profiles = {"a":dict(available=[t["fileId"] for t in tracks])}
    return preview(name, profiles, tracks, year=2026, **kw)


def files(result):
    return [t["fileId"] for t in result["tracks"]]


class Playlists(unittest.TestCase):
    def test_intentions(self):
        cases = {
            "Rap d’anthologie": ("rap", "classic", 2000, dict(originalYear=2026)),
            "Rap vénère": ("rap", "aggressive", 1999, dict(energy=74)),
            "Hip-hop moderne": ("hip-hop", "trap", 2021, dict(originalYear=2000)),
            "Métal et Rock": ("metal", "heavy", 1982, dict(genres=["rap"])),
            "Rock alternatif": ("rock", "indie", 2000, dict(traits=["riff"])),
            "Sport": ("house", "steady", 1980, dict(traits=["steady","breaks"])),
            "Route en famille": ("rock", "indie", 1990, dict(familyApproved=False)),
            "Électro / French Touch": ("house", "filtered", 1999, dict(traits=[])),
            "Chanson à texte": ("folk", "story", 2010, dict(traits=["story","instrumental"])),
            "Pop actuelle": ("pop", "soft", 2024, dict(originalYear=1999)),
        }
        self.assertEqual(list(cases), list(RULES))
        for name,(genre,trait,year,fail) in cases.items():
            with self.subTest(name=name):
                good=dict(genres=[genre],traits=[trait],originalYear=year,energy=78,familyApproved=True)
                self.assertEqual(files(draft([song("x",**good),song("y",**dict(good,**fail))],name)),["x"])

    def test_family(self):
        tracks=[song("a"),song("b",explicit=False),song("c",explicit=True,familyApproved=True)]
        result=draft(tracks,"Route en famille")
        self.assertEqual(files(result),[])
        self.assertTrue(result["warnings"])

    def test_group(self):
        tracks=[song(str(i)) for i in range(9)]+[song("offline",playable=False)]
        a=dict(available=list("012345678")+["offline"], favorites=list("0123"), consent=["a","b"])
        b=dict(available=list("01234567")+["offline"], plays={i:1 for i in "4567"})
        profiles=dict(a=a,b=b)
        for group in [[], ["a","b","c"]]:
            b["consent"]=group
            with self.assertRaises(ValueError):
                draft(tracks,profiles=profiles)
        b["consent"]=["a","b"]
        result=draft(tracks,profiles=profiles,count=4)
        self.assertEqual(files(result),list("0415"))
        self.assertNotIn("Favori",str(result))
        self.assertFalse(result["warnings"])
        self.assertEqual(set(files(draft(tracks,profiles=profiles))),set("01234567"))
        b["rejected"]=["0"]
        self.assertNotIn("0",files(draft(tracks,profiles=profiles)))
        b.pop("available")
        self.assertFalse(files(draft(tracks,profiles=profiles)))

    def test_versions(self):
        tracks=[song("a"),song("b",recordingId="reca"),song("c",artist="Artiste a",title="Titre a (Live)"),
                song("d",versionGroup="v"),song("e",versionGroup="v")]
        self.assertEqual(files(draft(tracks)),["a","d"])
        self.assertFalse(files(draft(tracks,excluded=["a","e"])))

    def test_indirect_rejection(self):
        tracks=[song("a"),song("b",recordingId="reca",versionGroup="v"),song("c",versionGroup="v")]
        profiles={"u":dict(available=["c"],rejected=["a"])}
        self.assertFalse(files(draft(tracks,profiles=profiles)))
        with self.assertRaises(ValueError):
            draft([song("a"),song("a")])

    def test_revision_and_seeds(self):
        tracks=[song("a"),song("b",artist="Duo"),song("c",artist="Duo"),song("d",artist="Duo")]
        profiles={"a":dict(available=list("abcd"),examples=["b"],rejected=["d"])}
        result=draft(tracks,profiles=profiles,count=3)
        self.assertEqual(files(result),["b","a","c"])
        self.assertEqual(set(result),{"name","profileIds","tracks","warnings"})
        self.assertEqual(set(result["tracks"][0]),{"fileId","recordingId","title","artist","durationMs","reasons"})
        self.assertIn("Proche d’un titre exemple",result["tracks"][2]["reasons"])
        self.assertEqual(files(draft(tracks,profiles=profiles,order=["c","a"])),["c","a"])
        for order in [["b","b"],["d"]]:
            with self.assertRaises(ValueError):
                draft(tracks,profiles=profiles,order=order)

    def test_curve_and_history(self):
        tracks=[song("a",energy=62),song("b",energy=77),song("c",energy=58)]
        self.assertEqual(files(draft(tracks,count=3)),["c","b","a"])
        result=draft(tracks,profiles={"u":dict(available=list("abc"),plays={"a":900},favorites=["b"])})
        self.assertEqual(files(result),["b","a","c"])
        self.assertIn("Déjà écouté",result["tracks"][1]["reasons"])


if __name__=="__main__":
    unittest.main()
