#!/usr/bin/env python3
"""Coach crypto : analyse, test sur le passé, mise, argent fictif, alertes. Aucun ordre réel, aucune clé."""
import argparse, json, math, os, random, subprocess, sys, time
from datetime import datetime, timezone

DIR = os.environ.get("COACH_CRYPTO_DIR", os.path.expanduser("~/coach-crypto"))
API = "https://data-api.binance.vision/api/v3/"   # prix publics, sans compte
MS = {"15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000, "1w": 604800000}
FIB = (0.236, 0.382, 0.5, 0.618, 0.786)
K = 10        # bougies de chaque côté pour confirmer un sommet ou un creux
CHAUFFE = 200  # bougies nécessaires avant le premier calcul

# ---------- données ----------
def paire(s):
    s = s.upper().replace("/", "").replace("-", "")
    return s if len(s) > 5 and s.endswith(("USDT", "USDC", "EUR", "BTC")) else s + "USDT"

def api(chemin):
    r = subprocess.run(["curl", "-sS", "-m", "30", API + chemin], capture_output=True, text=True)
    if r.returncode:
        sys.exit("Prix inaccessibles : " + r.stderr.strip())
    try:
        d = json.loads(r.stdout)
    except ValueError:
        sys.exit("Réponse illisible de la source de prix : " + r.stdout[:200])
    if isinstance(d, dict) and "code" in d:
        sys.exit("La source de prix refuse : %s (paire inconnue ?)" % d.get("msg"))
    return d

def bougies(sym, itv):
    """Bougies TERMINÉES seulement : [ouverture_ms, open, high, low, close, volume]."""
    os.makedirs(DIR + "/cache", exist_ok=True)
    f = "%s/cache/%s-%s.json" % (DIR, sym, itv)
    b = json.load(open(f)) if os.path.exists(f) else []
    if not os.environ.get("COACH_CRYPTO_HORS_LIGNE"):
        while True:
            debut = b[-1][0] + 1 if b else 1483228800000
            lot = api("klines?symbol=%s&interval=%s&limit=1000&startTime=%d" % (sym, itv, debut))
            now = time.time() * 1000
            b += [[x[0]] + [float(v) for v in x[1:6]] for x in lot if x[6] < now]
            if len(lot) < 1000:
                break
        json.dump(b, open(f, "w"))
    if len(b) < CHAUFFE + 100:
        sys.exit("Historique trop court pour %s en %s (%d bougies)." % (sym, itv, len(b)))
    return b

def jour(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%d/%m/%Y %Hh UTC")

def n(x):
    d = 0 if abs(x) >= 1000 else 2 if abs(x) >= 1 or not x else min(10, 3 - math.floor(math.log10(abs(x))))
    return format(x, ",.%df" % d).replace(",", " ").replace(".", ",")

def pc(x):
    return format(x * 100, "+,.0f").replace(",", " ") + " %"

# ---------- indicateurs (la valeur i n'utilise que les bougies 0..i) ----------
def sma(v, p):
    out, s = [None] * len(v), 0.0
    for i, x in enumerate(v):
        s += x - (v[i - p] if i >= p else 0)
        if i >= p - 1:
            out[i] = s / p
    return out

def ema(v, p):
    out, a = [v[0]], 2 / (p + 1)
    for x in v[1:]:
        out.append(out[-1] + a * (x - out[-1]))
    return out

def rsi(c, p=14):
    out, g, l = [None] * len(c), 0.0, 0.0
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        if i <= p:
            g += max(d, 0) / p; l += max(-d, 0) / p
        else:
            g = (g * (p - 1) + max(d, 0)) / p; l = (l * (p - 1) + max(-d, 0)) / p
        if i >= p:
            out[i] = 100 - 100 / (1 + g / l) if l else 100.0
    return out

def macd(c):
    m = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
    return m, ema(m, 9)

def pivots(b):
    """(i_confirmation, i_pivot, 'H' ou 'B', prix) : connu seulement K bougies après."""
    out = []
    for i in range(K, len(b) - K):
        w = b[i - K:i + K + 1]
        if b[i][2] == max(x[2] for x in w): out.append((i + K, i, "H", b[i][2]))
        if b[i][3] == min(x[3] for x in w): out.append((i + K, i, "B", b[i][3]))
    return out

# ---------- règles : 1 = en position, décidé à la clôture i, exécuté à l'ouverture i+1 ----------
def suivre(cond):
    return lambda b: [1 if x else 0 for x in cond(b)]

def r_tendance(b):
    c = [x[4] for x in b]
    return [m is not None and x > m for x, m in zip(c, sma(c, 200))]

def r_croisement(b):
    c = [x[4] for x in b]
    return [l is not None and s > l for s, l in zip(sma(c, 50), sma(c, 200))]

def r_macd(b):
    return [m > s for m, s in zip(*macd([x[4] for x in b]))]

def r_rsi(b):
    p, out = 0, []
    for r in rsi([x[4] for x in b]):
        if r is not None:
            p = 1 if r < 30 else 0 if r > 50 else p
        out.append(p)
    return out

def cassure(volume):
    def f(b):
        vm, p, out = sma([x[5] for x in b], 20), 0, []
        for i, x in enumerate(b):
            if i >= 20:
                if not p and x[4] > max(y[2] for y in b[i - 20:i]) and (not volume or x[5] > 1.5 * vm[i - 1]):
                    p = 1
                elif p and x[4] < min(y[3] for y in b[i - 10:i]):
                    p = 0
            out.append(p)
        return out
    return f

def rebond(niveau, marge=0.168):
    """Repli jusqu'au niveau après une hausse confirmée, clôture au-dessus : achat.
    Sortie à l'ancien sommet, ou si la clôture passe `marge` plus bas (0,618 -> 0,786)."""
    def f(b):
        pv, j, bas, haut, pris = pivots(b), 0, None, None, None
        p, but, stop, out = 0, 0, 0, []
        for i, x in enumerate(b):
            while j < len(pv) and pv[j][0] <= i:
                if pv[j][2] == "B": bas = pv[j]
                else: haut = pv[j]
                j += 1
            if p and (x[4] >= but or x[4] < stop):
                p = 0
            elif not p and bas and haut and bas[1] < haut[1] and haut[1] != pris and haut[3] > bas[3]:
                h, e = haut[3], haut[3] - bas[3]
                if x[3] <= h - niveau * e and h - niveau * e < x[4] < h:
                    p, but, stop, pris = 1, h, h - (niveau + marge) * e, haut[1]
            out.append(p)
        return out
    return f

REGLES = [
    ("Tendance (prix > moyenne 200)", suivre(r_tendance)),
    ("Croisement moyennes 50/200", suivre(r_croisement)),
    ("MACD", suivre(r_macd)),
    ("RSI (achat sous 30)", r_rsi),
    ("Cassure de résistance", cassure(False)),
    ("Cassure + gros volume", cassure(True)),
    ("Rebond Fibonacci 38,2 %", rebond(0.382)),
    ("Rebond Fibonacci 50 %", rebond(0.5)),
    ("Rebond Fibonacci 61,8 %", rebond(0.618)),
]
TEMOINS = [0.30, 0.34, 0.43, 0.46, 0.54, 0.57, 0.66, 0.70]  # niveaux sans rapport avec Fibonacci

# ---------- test ----------
def mesurer(b, pos, cout, a, z):
    """Position pos[i] tenue de l'ouverture i+1 à l'ouverture i+2, pour i dans [a, z)."""
    lc, eq, pic, dd, trades, avant, dedans, entree, gagnes = math.log(1 - cout), 0.0, 0.0, 0.0, 0, 0, 0, 0.0, 0
    for i in range(a, z):
        p = pos[i]
        if p and not avant:
            entree = eq; eq += lc; trades += 1
        elif avant and not p:
            eq += lc; gagnes += eq > entree
        if p:
            eq += math.log(b[i + 2][1] / b[i + 1][1]); dedans += 1
        avant = p
        pic = max(pic, eq); dd = min(dd, eq - pic)
    if avant:
        eq += lc; gagnes += eq > entree; dd = min(dd, eq - pic)
    return dict(gain=math.exp(eq) - 1, baisse=math.exp(dd) - 1, trades=trades,
                temps=dedans / (z - a), reussite=gagnes / trades if trades else 0)

def chance(b, pos, a, z, tirages=1000):
    """Part des décalages au hasard (mêmes durées, mêmes frais) que la règle bat."""
    r = [math.log(b[i + 2][1] / b[i + 1][1]) for i in range(a, z)]
    m, cum = len(r), [0.0]
    for x in r + r:
        cum.append(cum[-1] + x)
    seg, d = [], None
    for i in range(m + 1):
        p = i < m and pos[a + i]
        if p and d is None: d = i
        if not p and d is not None: seg.append((d, i)); d = None
    if not seg: return None
    tot = lambda s: sum(cum[f + s] - cum[e + s] for e, f in seg)
    vrai, g = tot(0), random.Random(1)
    return sum(vrai > tot(g.randrange(1, m)) for _ in range(tirages)) / tirages

def tester(b, cout):
    a, z = CHAUFFE, len(b) - 2
    mi = (a + z) // 2
    garder = [1] * len(b)
    def ligne(nom, pos):
        t = mesurer(b, pos, cout, a, z)
        t.update(nom=nom, g1=mesurer(b, pos, cout, a, mi)["gain"], g2=mesurer(b, pos, cout, mi, z)["gain"], pos=pos[-1])
        return t
    ref, res = ligne("Acheter et garder", garder), []
    for nom, f in REGLES:
        pos = f(b)
        t = ligne(nom, pos)
        t["chance"] = chance(b, pos, a, z)
        mieux = (t["g1"] > ref["g1"]) + (t["g2"] > ref["g2"])
        if t["trades"] < 20: t["verdict"] = "trop peu d'essais"
        elif mieux == 2 and t["chance"] >= 0.95 and min(t["g1"], t["g2"]) > 0: t["verdict"] = "a battu garder"
        elif t["gain"] > ref["gain"] or mieux == 2: t["verdict"] = "pas fiable"
        else: t["verdict"] = "moins bien que garder"
        res.append(t)
    return ref, res, (b[a + 1][0], b[mi + 1][0], b[z + 1][0])

def cmd_tester(o):
    sym = paire(o.crypto); b = bougies(sym, o.unite); cout = (o.frais + o.glissement) / 100
    ref, res, (d0, dm, d1) = tester(b, cout)
    print("%s, bougies %s, du %s au %s. Coût par achat ou vente : %.2f %%." % (sym, o.unite, jour(d0), jour(d1), cout * 100))
    print("Moitié 1 / moitié 2 : coupure le %s. Hasard = part des tirages au hasard battus (95 %% ou plus : solide).\n" % jour(dm))
    print("| Règle | Gain total | Moitié 1 | Moitié 2 | Pire baisse | Essais | Gagnants | Temps investi | Hasard | Verdict |\n|" + "---|" * 10)
    for t in [ref] + res:
        h = t.get("chance")
        print("| %s | %s | %s | %s | %s | %d | %.0f %% | %.0f %% | %s | %s |" % (t["nom"], pc(t["gain"]), pc(t["g1"]), pc(t["g2"]),
              pc(t["baisse"]), t["trades"], t["reussite"] * 100, t["temps"] * 100, "-" if h is None else "%.0f %%" % (h * 100), t.get("verdict", "référence")))
    tem = sorted(mesurer(b, rebond(x)(b), cout, CHAUFFE, len(b) - 2)["gain"] for x in TEMOINS)
    med = (tem[3] + tem[4]) / 2
    print("\nFibonacci est-il spécial ? Même règle avec 8 niveaux quelconques : gain médian %s (de %s à %s)." % (pc(med), pc(tem[0]), pc(tem[-1])))
    print("Le passé ne garantit rien. Avec 9 règles essayées, l'une peut paraître bonne par chance.")

# ---------- analyse ----------
def cmd_analyser(o):
    sym = paire(o.crypto); b = bougies(sym, o.unite); c = [x[4] for x in b]; i = len(b) - 1; px = c[i]
    m50, m200, r = sma(c, 50)[i], sma(c, 200)[i], rsi(c)[i]
    m, s = macd(c); vm = sma([x[5] for x in b], 20)[i - 1]
    print("%s, bougies %s. Dernière bougie terminée : ouverte le %s, clôture %s.\n" % (sym, o.unite, jour(b[i][0]), n(px)))
    print("- Tendance : prix %s la moyenne 200 (%s) ; moyenne 50 à %s" % ("au-dessus de" if px > m200 else "en dessous de", n(m200), n(m50)))
    print("- RSI 14 : %.0f (%s)" % (r, "survendu" if r < 30 else "suracheté" if r > 70 else "neutre"))
    print("- MACD : %s son signal" % ("au-dessus de" if m[i] > s[i] else "en dessous de"))
    print("- Volume : %s fois la moyenne des 20 bougies précédentes" % format(b[i][5] / vm if vm else 0, ".1f").replace(".", ","))
    pv = pivots(b)
    haut = [p for p in pv if p[2] == "H"][-1]; bas = [p for p in pv if p[2] == "B"][-1]
    niv = sorted({p[3] for p in pv[-40:]})
    print("- Résistances (anciens sommets ou creux au-dessus) : %s" % (", ".join(n(x) for x in [x for x in niv if x > px][:3]) or "aucune récente"))
    print("- Supports (en dessous) : %s" % (", ".join(n(x) for x in [x for x in niv if x < px][::-1][:3]) or "aucun récent"))
    statut = "confirmée"
    if px < bas[3] or px > haut[3]:  # le prix a quitté le mouvement : on prend celui en cours
        statut = "en cours (niveaux provisoires, l'extrémité peut encore bouger)"
        if px < bas[3]:
            k = min(range(haut[1], i + 1), key=lambda k: b[k][3]); bas = (i, k, "B", b[k][3])
        else:
            k = max(range(bas[1], i + 1), key=lambda k: b[k][2]); haut = (i, k, "H", b[k][2])
    e, monte = haut[3] - bas[3], bas[1] < haut[1]
    if e > 0:
        print("\nFibonacci sur la %s " % ("hausse" if monte else "baisse") + statut + " : creux %s (%s), sommet %s (%s)" % (n(bas[3]), jour(b[bas[1]][0]), n(haut[3]), jour(b[haut[1]][0])))
        for f in FIB:
            v = haut[3] - f * e if monte else bas[3] + f * e
            print("- %s %% : %s (%s du prix)" % (str(round(f * 100, 1)).replace(".", ","), n(v), format((v / px - 1) * 100, "+.1f").replace(".", ",") + " %"))
    cout = (o.frais + o.glissement) / 100
    ref, res, _ = tester(b, cout)
    print("\nCe que disent les règles maintenant, et ce qu'elles valaient sur le passé (garder : %s, frais compris) :" % pc(ref["gain"]))
    for t in res:
        print("- %s : %s ; passé %s, %s" % (t["nom"], "en position" if t["pos"] else "hors marché", pc(t["gain"]), t["verdict"]))

# ---------- mise ----------
def calcul_mise(capital, risque, entree, stop, cout):
    if capital <= 0 or not 0 < risque <= 100 or entree <= 0 or stop <= 0:
        sys.exit("Capital, risque, entrée et stop doivent être positifs (risque : 100 % au plus).")
    if stop >= entree: sys.exit("Le stop doit être sous le prix d'entrée (achat seulement).")
    perte1 = entree - stop + cout * (entree + stop)
    q = min(capital * risque / 100 / perte1, capital / (entree * (1 + cout)))
    return q, q * perte1

def cmd_miser(o):
    cout = (o.frais + o.glissement) / 100
    q, perte = calcul_mise(o.capital, o.risque, o.entree, o.stop, cout)
    print("Mise : %s, soit %.8f unité" % (n(q * o.entree), q))
    print("Perte si le stop est touché, frais compris : %s (%.2f %% du capital)" % (n(perte), perte / o.capital * 100))
    if perte < o.capital * o.risque / 100 * 0.999: print("Mise limitée au capital disponible (pas de levier).")
    if o.objectif:
        if o.objectif <= o.entree: sys.exit("L'objectif doit être au-dessus du prix d'entrée.")
        g = q * (o.objectif - o.entree - cout * (o.entree + o.objectif))
        print("Gain si l'objectif est touché : %s, soit %.1f fois la perte" % (n(g), g / perte))
        if g <= 0: print("Objectif trop proche : les frais mangent tout le gain.")
        else: print("Il faut gagner plus de %.0f %% du temps pour ne pas perdre." % (100 * perte / (perte + g)))
    print("Un stop peut être exécuté plus bas que prévu si le prix chute d'un coup.")

# ---------- argent fictif ----------
def journal(j=None):
    f = DIR + "/journal.json"
    if j is None:
        return json.load(open(f)) if os.path.exists(f) else {"capital": 1000.0, "ouverts": [], "fermes": []}
    os.makedirs(DIR, exist_ok=True)
    json.dump(j, open(f + ".tmp", "w"), indent=1, ensure_ascii=False); os.replace(f + ".tmp", f)

def prix(sym):
    return float(api("ticker/price?symbol=" + sym)["price"])

def fermer(j, t, px, raison, quand):
    cout = t["cout"]
    t.update(sortie=px, raison=raison, ferme=quand, resultat=t["q"] * (px - t["entree"] - cout * (px + t["entree"])))
    j["capital"] += t["resultat"]; j["ouverts"].remove(t); j["fermes"].append(t)

def suivre_positions(j):
    """Ferme les positions dont le stop ou l'objectif a été touché. Doute dans une même minute : stop."""
    for t in list(j["ouverts"]):
        debut = t["vu"]
        while t in j["ouverts"]:
            lot = api("klines?symbol=%s&interval=1m&limit=1000&startTime=%d" % (t["sym"], debut))
            for x in lot:
                o_, h, l = float(x[1]), float(x[2]), float(x[3])
                if l <= t["stop"]: fermer(j, t, min(o_, t["stop"]), "stop", x[0]); break
                if t["objectif"] and h >= t["objectif"]: fermer(j, t, t["objectif"], "objectif", x[0]); break
                t["vu"] = x[0]
            if len(lot) < 1000: break
            debut = lot[-1][0] + 1

def cmd_fictif(o):
    j = journal()
    if o.action == "capital":
        if j["ouverts"] or j["fermes"]: sys.exit("Le journal a déjà des positions : le capital de départ ne change plus.")
        if not o.montant or o.montant <= 0: sys.exit("Indique --montant.")
        j["capital"] = o.montant
    else:
        suivre_positions(j)
    if o.action == "ouvrir":
        if not o.crypto or not o.stop: sys.exit("Il faut --crypto et --stop : la sortie se fixe avant d'entrer.")
        sym = paire(o.crypto); px = prix(sym); cout = (o.frais + o.glissement) / 100
        if o.objectif and o.objectif <= px: sys.exit("L'objectif doit être au-dessus du prix actuel (%s)." % n(px))
        libre = j["capital"] - sum(t["q"] * t["entree"] * (1 + t["cout"]) for t in j["ouverts"])
        if libre <= 0: sys.exit("Plus de capital fictif disponible.")
        q, perte = calcul_mise(j["capital"], o.risque, px, o.stop, cout)
        q = min(q, libre / (px * (1 + cout)))
        now = int(time.time() * 1000)
        j["ouverts"].append(dict(id=len(j["ouverts"]) + len(j["fermes"]) + 1, sym=sym, q=q, entree=px, stop=o.stop,
                                 objectif=o.objectif, cout=cout, ouvert=now, vu=(now // 60000 + 1) * 60000, note=o.note))
    if o.action == "fermer":
        t = next((t for t in j["ouverts"] if t["id"] == o.id), None)
        if not t: sys.exit("Aucune position ouverte avec ce numéro.")
        fermer(j, t, prix(t["sym"]), "à la main", int(time.time() * 1000))
    journal(j)
    print("Capital fictif : %s" % n(j["capital"]))
    for t in j["ouverts"]:
        px = prix(t["sym"])
        print("- n°%d %s : entrée %s, stop %s, objectif %s, prix %s, en cours %s" % (t["id"], t["sym"], n(t["entree"]), n(t["stop"]),
              n(t["objectif"]) if t["objectif"] else "aucun", n(px), n(t["q"] * (px - t["entree"] - t["cout"] * (px + t["entree"])))))
    if j["fermes"]:
        g = [t["resultat"] for t in j["fermes"]]
        print("Terminées : %d, gagnantes %d, résultat %s" % (len(g), sum(x > 0 for x in g), n(sum(g))))
        for t in j["fermes"][-5:]:
            print("- n°%d %s : %s → %s (%s), %s" % (t["id"], t["sym"], n(t["entree"]), n(t["sortie"]), t["raison"], n(t["resultat"])))
        if len(g) < 30: print("Moins de 30 essais : trop tôt pour conclure quoi que ce soit.")

# ---------- alertes ----------
def cmd_alerter(o):
    if not (o.dessus or o.dessous): sys.exit("Indique --dessus ou --dessous.")
    sym = paire(o.crypto)
    while True:
        px = prix(sym)
        if (o.dessus and px >= o.dessus) or (o.dessous and px <= o.dessous):
            txt = "%s est à %s" % (sym, n(px))
            print("ALERTE : " + txt)
            if sys.platform == "darwin":
                subprocess.run(["osascript", "-e", 'display notification "%s" with title "Alerte crypto" sound name "Glass"' % txt])
            return
        if not o.attendre:
            print("Pas atteint : %s est à %s" % (sym, n(px))); return
        time.sleep(60)

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    def ajouter(nom, f, unite=False):
        q = sp.add_parser(nom); q.set_defaults(f=f)
        q.add_argument("--frais", type=float, default=0.1, help="%% par achat ou vente")
        q.add_argument("--glissement", type=float, default=0.05, help="%% perdu à l'exécution")
        if unite: q.add_argument("crypto"); q.add_argument("--unite", choices=list(MS), default="1d")
        return q
    ajouter("analyser", cmd_analyser, True); ajouter("tester", cmd_tester, True)
    q = ajouter("miser", cmd_miser)
    for x in ("capital", "entree", "stop"): q.add_argument("--" + x, type=float, required=True)
    q.add_argument("--risque", type=float, default=1); q.add_argument("--objectif", type=float)
    q = ajouter("fictif", cmd_fictif); q.add_argument("action", choices=["capital", "ouvrir", "voir", "fermer"])
    q.add_argument("--crypto"); q.add_argument("--note", default=""); q.add_argument("--id", type=int)
    for x in ("montant", "stop", "objectif"): q.add_argument("--" + x, type=float)
    q.add_argument("--risque", type=float, default=1)
    q = ajouter("alerter", cmd_alerter); q.add_argument("crypto"); q.add_argument("--attendre", action="store_true")
    q.add_argument("--dessus", type=float); q.add_argument("--dessous", type=float)
    o = p.parse_args(); o.f(o)

if __name__ == "__main__":
    main()
