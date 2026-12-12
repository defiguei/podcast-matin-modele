#!/usr/bin/env python3
"""Podcast du matin.

Chaque matin, ce script :
  1. lit les réglages tenus par ton bot (Cloudflare), réglés dans l'application ;
  2. lit ton agenda (lien iCal secret) et des flux d'actualités (RSS) ;
  3. repère tes déplacements à venir et cherche les actus de ces lieux ;
  4. fait écrire par Gemini un dialogue à deux voix, façon NotebookLM ;
  5. le met en voix avec Gemini TTS et confie le MP3 à ton bot : il t'attend dans
     l'application et ton flux privé, une notification te prévient.

Modes :
  python podcast.py                          → épisode du jour
  python podcast.py --mode rattrapage        → seulement si l'épisode du jour n'est pas parti
  python podcast.py --regles R3,R5           → épisode qui traite aussi ces règles
  python podcast.py --recherche R5 --format ecrit|plus|audio|point
                                             → résultats d'une recherche (idées, lieux, liens)
                                               ou mini-podcast sur ces règles
  python podcast.py --echantillons Aoede,Kore → extraits audio de voix
  python podcast.py --sans-envoi             → épisode écrit dans sortie/, rien n'est envoyé

Réglages : tenus par le bot (Cloudflare), lus au début de chaque épisode ; à
défaut, sa sauvegarde quotidienne (preferences.json), puis reglages.toml.
Technique (modèles, MP3…) : reglages.toml — Mémoire (débit, dernier épisode) : memoire.json
Clés : secrets GitHub (voir README.md).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import functools
import hashlib
import html
import json
import os
import re
import struct
import sys
import time
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse
from zoneinfo import ZoneInfo

import feedparser
import icalendar
import lameenc
import recurring_ical_events
import requests
import x_wr_timezone

import lectures
import pays as pays_auditeur
import regles as moteur
from liaison import Bot, appliquer_cles, config_de_secours, secrets_presents
from pochette import creer_pochette
from sources import Sources

RACINE = Path(__file__).resolve().parent
FICHIER_MEMOIRE = "memoire.json"
FICHIER_PREFERENCES = "preferences.json"   # tenu par le bot instantané (Cloudflare)
URL_GEMINI = "https://generativelanguage.googleapis.com/v1beta/interactions"
URL_RECHERCHE = "https://news.google.com/rss/search?q={requete}&hl={langue}&gl={pays}&ceid={pays}:{langue}"
NAVIGATEUR = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
TAUX_PAR_DEFAUT = 24_000          # Gemini TTS : 24 kHz, mono, 16 bits
SEUIL_SCRIPT_COURT = 0.9         # sous 90 % des mots visés, on demande plus long
REMPLISSAGE_MIN = 0.3            # garde-fous du réglage de longueur de chaque modèle (mots écrits / mots demandés) :
REMPLISSAGE_MAX = 1.5            # un modèle léger écrit parfois moins de la moitié de ce qu'on lui demande, un autre déborde
CARACTERES_PAR_SECONDE = 18       # débit moyen d'une voix française (mesuré : 15 à 21)

JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]

# Vitesse de parole : consigne de style pour Gemini TTS (champ « style » de chaque
# réplique, documenté avec « speaking slowly » / « speaking rapidly »), et mots par
# minute visés pour que la durée de l'épisode reste juste.
VITESSES: dict[str, tuple[str, int]] = {
    "très lente": ("speaking slowly and calmly", 140),
    "lente": ("speaking a little slowly", 160),
    "normale": ("", 180),
    "rapide": ("speaking a little rapidly", 205),   # mesuré : 206 mots/min
    "très rapide": ("speaking rapidly", 225),
}

# Indices qu'un événement est un déplacement ou une sortie (en plus d'un lieu renseigné).
INDICES_DEPLACEMENT = re.compile(
    r"\b(voyage|vol|avion|train|tgv|h[oô]tel|s[ée]jour|vacances|congr[eè]s|conf[ée]rence|"
    r"salon|week-?end|visite|d[ée]placement|excursion|a[ée]roport|gare|flight|trip|airbnb|"
    r"rencontre|concert|spectacle|th[ée][âa]tre|op[ée]ra|mus[ée]e|expo(sition)?|festival|"
    r"match|restaurant|resto)\b",
    re.IGNORECASE)
INDICE_VILLE = re.compile(r"\b(à|au|aux|en)\s+[A-ZÉÈÀÂÎÔ][\w'-]+")
# Événements des derniers jours montrés au repérage des déplacements : l'aller d'un voyage déjà commencé.
JOURS_RECENTS = 7

# Sons non verbaux compris par Gemini TTS ; toute autre balise <...> est retirée.
BALISES_AUTORISEES = {
    "laugh", "laughter", "chuckle", "chuckles", "giggle", "sigh", "sighs",
    "breath", "short pause", "long pause", "gasp", "exhales", "phew", "tsk",
    "snicker", "throat-clearing",
}
MAX_BALISES = 6
MAX_REACTIONS = 4

# Ton de l'épisode (réglé depuis le bot).
TONS = {
    "naturel": "",
    "serieux": "Ton sérieux et posé : peu de plaisanteries, des transitions sobres.",
    "detendu": "Ton détendu et complice, comme entre amis.",
    "humour": "Beaucoup d'humour et de légèreté, sans jamais tourner en dérision un sujet grave.",
    "enthousiaste": "Ton enthousiaste et énergique, curieux, qui donne envie de s'intéresser à chaque sujet.",
    "calme": "Ton calme et doux, rythme tranquille, phrases apaisées : on accompagne un réveil en douceur.",
    "radio": "Ton de matinale d'information radio : précis, rythmé, factuel, transitions nettes.",
    "pedagogue": "Ton pédagogue : explique le contexte et les mots difficiles simplement, sans être condescendant.",
    "direct": "Ton direct et concis : l'essentiel d'abord, phrases courtes, pas de bavardage.",
    "pince_sans_rire": "Humour pince-sans-rire : ironie légère et discrète, jamais sur un sujet grave.",
    "chaleureux": "Ton chaleureux et bienveillant, proche de l'auditeur, attentionné.",
    "motivant": "Ton motivant et encourageant, tourné vers ce que l'auditeur peut faire de sa journée.",
    "conteur": "Ton de conteur : raconte chaque sujet comme une petite histoire, avec un début et une chute.",
}
INSTRUCTIONS_RUBRIQUES = {
    "ouverture": "Ouverture (2 ou 3 répliques) : salutation, jour et date, ce qui attend l'auditeur aujourd'hui.",
    "agenda": ("L'agenda : d'abord les rendez-vous d'aujourd'hui (heure, lieu, ce qu'il faut préparer ou ne pas "
               "oublier), puis un aperçu des jours suivants en mettant en avant ce qui demande d'anticiper. Si rien "
               "n'est prévu dans les prochains jours mais qu'un prochain événement est indiqué, fais-en un petit "
               "sujet : quand c'est, et une idée utile pour s'y préparer."),
    "deplacements": ("Ses déplacements (voyages et sorties repérés dans son agenda), seulement si la section DÉPLACEMENTS est fournie : pour chacun, "
                     "rappelle quand c'est, propose deux ou trois idées d'activités, de visites ou de culture sur "
                     "place (ou autour du lieu de la sortie), puis les actus locales utiles. Pour les idées, "
                     "commence par les « sorties du moment » fournies (exposition, concert, spectacle, marché, "
                     "fête, festival datés pendant son séjour, sur place ou aux alentours) : dis leur date et leur "
                     "lieu tels qu'indiqués, mets le numéro de chacune dont tu parles dans « sources » (l'auditeur "
                     "y retrouve le lien), et préfère ce qui est local et de saison aux attractions ouvertes "
                     "toute l'année. Seulement s'il en manque, complète par une idée tirée de tes connaissances "
                     "générales (lieu emblématique, quartier, musée, spécialité), sans inventer d'événement daté, "
                     "d'horaire ni de prix. Si la section indique "
                     "qu'un lieu a déjà été présenté, fais court : un rappel de la date et une seule idée "
                     "nouvelle, jamais une des idées déjà proposées. Note chaque idée proposée dans « idees »."),
    "actu_locale": ("L'actu locale, seulement si la section ACTU LOCALE est fournie : {infos_locales} de "
                    "{ville}, en quelques répliques chacune : de quoi il s'agit et ce que ça change au quotidien. "
                    "Appuie-toi uniquement sur les articles fournis. Donne à chaque réplique le « sujet » dont elle parle (deux à cinq mots, ex. « Travaux rue de la Plaine »), un par sujet : l'auditeur s'en sert comme chapitres."),
    "approfondissements": ("À creuser, seulement si la section À APPROFONDIR est fournie : un segment "
                           "plus fouillé par sujet demandé (contexte, enjeux, ce qui va suivre), en t'appuyant "
                           "sur les articles fournis. Donne à chaque réplique le « sujet » dont elle parle (deux à cinq mots, ex. « Réforme des retraites »), un par sujet : l'auditeur s'en sert comme chapitres."),
    "actualites": ("Les actualités : choisis les {n} sujets les plus importants ou les plus intéressants pour "
                   "l'auditeur ({d_abord} d'abord s'il y en a, puis l'international). Pour chaque "
                   "sujet : de quoi il s'agit et pourquoi ça compte, en 2 à 5 répliques, avec des transitions naturelles. Donne à chaque réplique le « sujet » dont elle parle (deux à cinq mots, ex. « Budget vaudois adopté »), un par sujet : l'auditeur s'en sert comme chapitres."),
    "cloture": "Clôture (2 ou 3 répliques) : rappel du premier rendez-vous du jour s'il y en a un, puis le mot de la fin.",
}

REGLAGES_PAR_DEFAUT: dict[str, Any] = {
    "fuseau_horaire": "Europe/Zurich",
    "duree_minutes": 5,
    "nombre_sujets": 5,
    "vitesse_parole": "normale",
    "tutoiement": True,
    "prenom_auditeur": "",
    "ville_habituelle": "",
    "centres_interet": "",
    "jours_agenda": 7,
    "horizon_prochain_evenement_jours": 90,
    "jours_deplacements": 14,
    "max_deplacements": 2,
    "locale_articles": 3,
    "locale_sujets": 2,
    "locale_fraicheur_heures": 168,
    "locale_pause_deplacement": False,   # pas d'actu locale pendant un voyage repéré dans l'agenda
    "articles_actus": 40,
    "agendas_exclus": [],
    "inclure_notes_agenda": True,
    "articles_par_flux": 8,
    "fraicheur_heures": 36,
    "recherches_actus": True,
    "langue_actus": "fr",
    "pays_actus": "CH",
    "modeles_texte": ["gemini-3.8-flash", "gemini-3.6-flash"],
    "modeles_rapides": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    "modeles_voix": ["gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"],
    "reflexion": "medium",
    "debit_mp3_kbps": 64,
    "caracteres_par_requete_voix": 4500,
    "animateurs": [
        {"nom": "Léa", "voix": "Aoede"},
        {"nom": "Hugo", "voix": "Puck"},
    ],
    "flux": [
        {"nom": "Google Actualités – Suisse",
         "url": "https://news.google.com/rss?hl=fr&gl=CH&ceid=CH:fr"},
        {"nom": "RTS Info", "url": "https://www.rts.ch/info/?format=rss/news"},
        {"nom": "Le Monde", "url": "https://www.lemonde.fr/rss/une.xml"},
    ],
}

# ─────────────────────────────── utilitaires ────────────────────────────────

class ErreurPodcast(Exception):
    """Erreur expliquée en clair, pour le journal et pour l'application."""


class ModeleIndisponible(ErreurPodcast):
    """Le modèle n'existe pas, n'est pas ouvert à ce compte ou ne répond plus."""


class QuotaEpuise(ModeleIndisponible):
    """Quota gratuit du jour atteint pour ce modèle."""


class Surcharge(ModeleIndisponible):
    """Gêne passagère (pas de réponse, panne) : réessayer plus tard."""


class Refus(Surcharge):
    """Requête refusée (429). Chaque refus compte dans le quota du jour :
    on ne réessaie ce modèle que si Google indique quand revenir."""


class RequeteRefusee(ErreurPodcast):
    """Requête jugée invalide par l'API (HTTP 400)."""


class ReponseIllisible(ErreurPodcast):
    """Gemini a répondu, mais pas un JSON exploitable (réponse coupée, bouclée…)."""

    def __init__(self, detail: str, message: str = "") -> None:
        self.detail = detail
        super().__init__(message or f"La réponse de Gemini n'est pas un JSON valide ({detail}).")


def journal(message: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def masquer(url: str) -> str:
    """Ne garde que le domaine d'une adresse (les liens iCal sont secrets)."""
    try:
        return f"{urlparse(url).netloc or url[:20]}/…"
    except ValueError:
        return "(adresse masquée)"


def nettoyer_html(texte: str) -> str:
    texte = re.sub(r"(?is)<(script|style).*?</\1>", " ", texte or "")
    texte = re.sub(r"(?s)<[^>]+>", " ", texte)
    texte = html.unescape(texte)
    return re.sub(r"\s+", " ", texte).strip()


def tronquer(texte: str, longueur: int) -> str:
    texte = texte.strip()
    if len(texte) <= longueur:
        return texte
    coupe = texte[:longueur].rsplit(" ", 1)[0]
    return coupe.rstrip(" ,;:.") + "…"


def sans_accents(texte: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", texte)
                   if not unicodedata.combining(c))


def cle_titre(titre: str) -> str:
    """Clé de comparaison pour repérer un même sujet repris par deux flux."""
    mots = re.findall(r"[a-z0-9]+", sans_accents(titre.lower()))
    return " ".join(m for m in mots if len(m) > 2)[:70]


MOTS_VIDES = frozenset(
    "les des aux une pour par sur dans avec est son ses qui que pas plus apres avant entre the and for "
    "ont sont leur leurs cette ces tout tous mais comme fait etait etre deja encore sans sous chez vers "
    "selon contre face lors depuis".split())


@functools.lru_cache(maxsize=4096)
def mots_significatifs(cle: str) -> frozenset:
    return frozenset(m for m in cle.split() if m not in MOTS_VIDES)


def meme_sujet(a: str, b: str) -> bool:
    """Deux titres (clés) qui parlent de la même chose : au moins trois mots importants
    en commun, et l'essentiel du plus court (« Trafic ferroviaire entre Lausanne et Yverdon
    repris dimanche » et « Reprise du trafic ferroviaire entre Yverdon et Lausanne dimanche »)."""
    if a == b:
        return True
    ma, mb = mots_significatifs(a), mots_significatifs(b)
    communs = len(ma & mb)
    return communs >= 3 and communs >= 0.6 * min(len(ma), len(mb))


def deja_vu(cle: str, vus: set[str]) -> bool:
    return cle in vus or any(meme_sujet(cle, v) for v in vus)


def meme_lieu(a: str, b: str) -> bool:
    """« Saintes-Maries-de-la-Mer » et « Camarkas, Saintes Maries de la Mer », « Arles » et
    « Arles et Les Saintes-Maries-de-la-Mer » : le même déplacement."""
    ma, mb = mots_significatifs(cle_titre(a)), mots_significatifs(cle_titre(b))
    communs = len(ma & mb)
    return communs >= 1 and communs >= 0.6 * min(len(ma), len(mb))


LONGUEUR_CONSIGNE = 300   # une consigne peut être une vraie phrase ; les autres listes restent courtes


def nettoyer_liste(valeur: Any, maximum: int = 15, longueur: int = 80) -> list[str]:
    """Liste de courtes chaînes, sans doublons (utile pour les réglages appris)."""
    resultat: list[str] = []
    vus: set[str] = set()
    for element in valeur if isinstance(valeur, list) else []:
        texte = tronquer(re.sub(r"\s+", " ", str(element)).strip(" .;"), longueur)
        cle = sans_accents(texte.lower())
        if texte and cle not in vus:
            vus.add(cle)
            resultat.append(texte)
    return resultat[:maximum]


def date_longue(jour: dt.date, avec_annee: bool = True) -> str:
    premier = "er" if jour.day == 1 else ""
    texte = f"{JOURS[jour.weekday()]} {jour.day}{premier} {MOIS[jour.month - 1]}"
    return f"{texte} {jour.year}" if avec_annee else texte


def heure_parlee(moment: dt.datetime) -> str:
    if moment.hour == 12 and moment.minute == 0:
        return "midi"
    if moment.hour == 0 and moment.minute == 0:
        return "minuit"
    return f"{moment.hour} h {moment.minute:02d}" if moment.minute else f"{moment.hour} h"


def heure_actuelle(fuseau: ZoneInfo) -> dt.datetime:
    return dt.datetime.now(fuseau)


# ───────────────────────── rattrapage d'un jour passé ─────────────────────────
# Une date vide touchée dans le calendrier des épisodes (ou « Remplacer » sur un épisode d'avant) :
# l'épisode se prépare comme ce matin-là. Les actus sont bornées à la fin de ce jour (FIN_ACTUS).
JOURS_RATTRAPAGE = 30
FIN_ACTUS: dt.datetime | None = None


def jour_de_rattrapage(texte: str, maintenant: dt.datetime) -> dt.date | None:
    """La date demandée si c'est un jour passé (30 jours au plus) ; aujourd'hui ou vide : None."""
    texte = str(texte or "").strip()
    if not texte:
        return None
    try:
        jour = dt.date.fromisoformat(texte[:10])
    except ValueError:
        raise ErreurPodcast(f"Date de rattrapage illisible : « {texte} ».")
    ecart = (maintenant.date() - jour).days
    if ecart == 0:
        return None
    if ecart < 0 or ecart > JOURS_RATTRAPAGE:
        raise ErreurPodcast(f"Un épisode se rattrape pour un jour passé, {JOURS_RATTRAPAGE} jours au plus (demandé : {jour}).")
    return jour


def config_du_jour(config: dict, par_jour: Any, jour: dt.date) -> dict:
    """Durée, ton et animateurs de l'épisode de ce jour de la semaine (durée et ton « selon le jour »,
    voix selon le jour ou tirées au sort) : le bot les donne pour chaque jour (« par_jour »), ce qui
    vaut aussi pour l'épisode d'un jour passé (rattrapage). Sans eux, la config reste telle quelle."""
    reglage = par_jour.get(moteur.JOURS_CODES[jour.weekday()]) if isinstance(par_jour, dict) else None
    if not isinstance(reglage, dict):
        return config
    config = dict(config)
    config["format"] = {**(config.get("format") or {}),
                        **{k: reglage[k] for k in ("duree_minutes", "ton") if reglage.get(k) is not None}}
    if isinstance(reglage.get("animateurs"), list) and reglage["animateurs"]:
        config["voix"] = {**(config.get("voix") or {}), "animateurs": reglage["animateurs"]}
    return config


def matin_du_jour(jour: dt.date, config_bot: dict, maintenant: dt.datetime) -> dt.datetime:
    """Le moment de l'épisode ce jour-là : son heure au planning, sinon l'heure habituelle de ce jour, sinon 7 h."""
    import horaire
    planning = config_bot.get("planning") or {}
    heure = None
    with contextlib.suppress(Exception):
        heure = horaire.heure_prevue(planning, jour) or (planning.get("jours") or {}).get(
            ["lun", "mar", "mer", "jeu", "ven", "sam", "dim"][jour.weekday()])
    try:
        h, m = (int(x) for x in str(heure or "07:00").split(":")[:2])
    except ValueError:
        h, m = 7, 0
    return dt.datetime(jour.year, jour.month, jour.day, h, m, tzinfo=maintenant.tzinfo)


def definir_jour_passe(matin: dt.datetime | None) -> None:
    """Borne les actus à la fin du jour rattrapé (None : plus de borne)."""
    global FIN_ACTUS
    FIN_ACTUS = None if matin is None else debut_du_jour(matin) + dt.timedelta(days=1)


def debut_du_jour(moment: dt.datetime) -> dt.datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def telecharger(url: str, delai: int = 30, essais: int = 3) -> bytes:
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    derniere_erreur: Exception | None = None
    for essai in range(essais):
        try:
            reponse = requests.get(
                url, timeout=delai,
                headers={"User-Agent": NAVIGATEUR, "Accept": "*/*",
                         "Accept-Language": pays_auditeur.profil()["accept_language"]})
            reponse.raise_for_status()
            return reponse.content
        except requests.RequestException as erreur:
            derniere_erreur = erreur
            time.sleep(2 * (essai + 1))
    statut = getattr(getattr(derniere_erreur, "response", None), "status_code", None)
    detail = f"HTTP {statut}" if statut else type(derniere_erreur).__name__
    raise ErreurPodcast(f"téléchargement impossible ({masquer(url)}, {detail})")


# ──────────────────────────── réglages et mémoire ───────────────────────────

def charger_reglages(chemin: Path) -> dict[str, Any]:
    reglages = json.loads(json.dumps(REGLAGES_PAR_DEFAUT))  # copie profonde
    if chemin.exists():
        with chemin.open("rb") as fichier:
            try:
                reglages.update(tomllib.load(fichier))
            except tomllib.TOMLDecodeError as erreur:
                raise ErreurPodcast(f"reglages.toml est mal formé : {erreur}") from erreur

    animateurs = reglages.get("animateurs") or []
    if len(animateurs) != 2 or not all(a.get("nom") and a.get("voix") for a in animateurs):
        raise ErreurPodcast("reglages.toml doit décrire exactement deux animateurs "
                            "(chacun avec un nom et une voix).")
    for animateur in animateurs:
        animateur["nom"] = str(animateur["nom"]).strip()
        animateur["voix"] = str(animateur["voix"]).strip()
    if identifiant(animateurs[0]["nom"]) == identifiant(animateurs[1]["nom"]):
        raise ErreurPodcast("Les deux animateurs doivent avoir des noms différents.")

    reglages["duree_minutes"] = max(2.0, min(12.0, float(reglages["duree_minutes"])))
    reglages["nombre_sujets"] = max(1, min(10, int(reglages["nombre_sujets"])))
    reglages["jours_agenda"] = max(1, min(31, int(reglages["jours_agenda"])))
    reglages["horizon_prochain_evenement_jours"] = max(
        reglages["jours_agenda"], min(365, int(reglages["horizon_prochain_evenement_jours"])))
    reglages["jours_deplacements"] = max(0, min(60, int(reglages["jours_deplacements"])))
    if reglages.get("vitesse_parole") not in VITESSES:
        reglages["vitesse_parole"] = "normale"
    reglages["ville_habituelle"] = str(reglages.get("ville_habituelle") or "").strip()
    reglages["debit_mp3_kbps"] = int(reglages["debit_mp3_kbps"])
    if reglages["debit_mp3_kbps"] not in (32, 40, 48, 56, 64, 80, 96, 112, 128, 160):
        reglages["debit_mp3_kbps"] = 64
    if reglages.get("reflexion") not in ("minimal", "low", "medium", "high"):
        reglages["reflexion"] = "medium"
    for cle in ("modeles_texte", "modeles_rapides", "modeles_voix"):
        if isinstance(reglages[cle], str):
            reglages[cle] = [reglages[cle]]
    return reglages


def identifiant(nom: str) -> str:
    """Nom de locuteur technique (ASCII) transmis à Gemini TTS."""
    return re.sub(r"[^A-Za-z0-9]", "", sans_accents(nom)) or "Animateur"


def memoire_vide() -> dict[str, Any]:
    return {
        "preferences": {
            "vitesse_parole": None, "duree_minutes": None, "ville_habituelle": None,
            "sujets_preferes": [], "sujets_a_eviter": [], "consignes": [],
        },
        "a_approfondir": [],
        "dernier_episode": {},
        "dernier_programme": "",       # date du dernier épisode programmé (hors épisodes à la demande)
        "debit_mots_minute": {},     # débit réellement mesuré, par vitesse
        "remplissage_modeles": {},   # par modèle : mots écrits / mots demandés (moyenne glissante) ; chaque modèle écrit plus ou moins long
        "articles_vus": {},          # titre normalisé → date : actus déjà racontées (pas deux fois en une semaine)
        "lieux_presentes": [],       # déplacements déjà présentés : lieu, dates, idées proposées
    }


def charger_memoire(chemin: Path) -> dict[str, Any]:
    memoire = memoire_vide()
    if not chemin.exists():
        return memoire
    try:
        lue = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError) as erreur:
        journal(f"memoire.json illisible, on repart de zéro ({erreur}).")
        return memoire
    if isinstance(lue, dict):
        for cle, valeur in lue.items():
            if cle == "preferences" and isinstance(valeur, dict):
                memoire["preferences"].update(valeur)
            elif cle in memoire:
                memoire[cle] = valeur
    return memoire


def charger_preferences(chemin: Path, memoire: dict) -> None:
    """Réglages tenus par le bot instantané (Cloudflare) : ils l'emportent sur memoire.json.
    Un sujet à approfondir ne compte que s'il a été demandé après le dernier épisode."""
    if not chemin.exists():
        return
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, ValueError) as erreur:
        journal(f"preferences.json illisible, ignoré ({erreur}).")
        return
    if isinstance(donnees.get("preferences"), dict):
        memoire["preferences"] = {**memoire_vide()["preferences"], **donnees["preferences"]}
    envoye = str((memoire.get("dernier_episode") or {}).get("envoye_le", ""))
    memoire["a_approfondir"] = [a for a in donnees.get("a_approfondir") or []
                                if isinstance(a, dict) and a.get("sujet")
                                and str(a.get("demande_le", "")) > envoye]


def sauver_memoire(chemin: Path, memoire: dict) -> None:
    chemin.write_text(json.dumps(memoire, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


URL_MODELES = "https://generativelanguage.googleapis.com/v1beta/models"


def version_modele(nom: str) -> tuple[int, int]:
    trouve = re.match(r"gemini-(\d+)(?:\.(\d+))?-", nom)
    return (int(trouve.group(1)), int(trouve.group(2) or 0)) if trouve else (0, 0)


def classer_modeles(noms: list[str]) -> dict[str, list[str]]:
    """Range les modèles disponibles : texte (Flash), rapides (Flash-Lite), voix (TTS),
    du plus récent au plus ancien ; les « preview » après les versions stables."""
    exclus = re.compile(r"image|live|native|audio|embedding|transcribe|translate|omni|latest|robotics|computer|veo|imagen")
    texte, rapides, voix = [], [], []
    for nom in noms:
        if not nom.startswith("gemini-") or version_modele(nom) == (0, 0):
            continue
        if "tts" in nom:
            # Les voix « preview » et « pro » refusent notre format (PCM, annotations de locuteur).
            if "preview" not in nom and "pro" not in nom:
                voix.append(nom)
        elif exclus.search(nom):
            continue
        elif re.fullmatch(r"gemini-[\d.]+-flash-lite(-preview)?", nom):
            rapides.append(nom)
        elif re.fullmatch(r"gemini-[\d.]+-flash(-preview)?", nom):
            texte.append(nom)
    def ordre(nom: str) -> tuple:
        majeure, mineure = version_modele(nom)
        return ("pro" in nom, "preview" in nom, "lite" in nom, -majeure, -mineure)
    return {"modeles_texte": sorted(texte, key=ordre)[:3], "modeles_rapides": sorted(rapides, key=ordre)[:3],
            "modeles_voix": sorted(voix, key=ordre)[:5]}


def decouvrir_modeles(reglages: dict, cle: str) -> dict[str, list[str]]:
    """Met à jour les listes de modèles d'après ceux réellement ouverts à la clé
    (une requête de liste, gratuite). En cas de souci : listes de reglages.toml."""
    if not reglages.get("decouverte_modeles", True) or not cle:
        return {}
    try:
        noms, page = [], ""
        for _ in range(5):
            reponse = requests.get(URL_MODELES, params={"pageSize": 1000, "pageToken": page},
                                   headers={"x-goog-api-key": cle}, timeout=20)
            reponse.raise_for_status()
            donnees = reponse.json()
            noms += [str(m.get("name", "")).removeprefix("models/") for m in donnees.get("models") or []
                     if "generateContent" in (m.get("supportedGenerationMethods") or [])]
            page = donnees.get("nextPageToken", "")
            if not page:
                break
    except Exception as erreur:   # liste indisponible : on garde reglages.toml
        journal(f"Liste des modèles indisponible ({type(erreur).__name__}) : modèles de reglages.toml.")
        return {}
    trouves = classer_modeles(noms)
    resultat = {}
    for cle_liste, decouverts in trouves.items():
        if decouverts:
            resultat[cle_liste] = decouverts
            if decouverts != list(reglages.get(cle_liste) or []):
                journal(f"Modèles ({cle_liste}) : {', '.join(decouverts)}")
    return resultat


def _borner_remplissage(valeur: float) -> float:
    return max(REMPLISSAGE_MIN, min(REMPLISSAGE_MAX, float(valeur)))


def _remplissages(memoire: dict) -> dict[str, float]:
    """Part des mots demandés que chaque modèle écrit vraiment (1 = il tient la longueur, moins = il écrit court).
    Mesurée à chaque épisode, pour le modèle qui a écrit le script."""
    mesures = memoire.get("remplissage_modeles")
    if not isinstance(mesures, dict):
        return {}
    return {str(m): _borner_remplissage(v) for m, v in mesures.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}


def remplissage_du_modele(effectifs: dict, modele: str | None) -> float:
    """Réglage de longueur du modèle (1 tant qu'il n'a pas été mesuré). Sans modèle précisé : le premier modèle principal."""
    if not modele:
        modele = next(iter(effectifs.get("modeles_texte") or []), None)
    return (effectifs.get("remplissages") or {}).get(modele, 1.0)


def reglages_effectifs(reglages: dict, memoire: dict) -> dict[str, Any]:
    """Ce que l'auditeur a demandé au bot l'emporte sur reglages.toml."""
    effectifs = dict(reglages)
    preferences = memoire.get("preferences") or {}
    if preferences.get("vitesse_parole") in VITESSES:
        effectifs["vitesse_parole"] = preferences["vitesse_parole"]
    if isinstance(preferences.get("duree_minutes"), (int, float)):
        effectifs["duree_minutes"] = max(2.0, min(12.0, float(preferences["duree_minutes"])))
    if preferences.get("ville_habituelle"):
        effectifs["ville_habituelle"] = str(preferences["ville_habituelle"])
    effectifs["sujets_preferes"] = nettoyer_liste(preferences.get("sujets_preferes"))
    effectifs["sujets_a_eviter"] = nettoyer_liste(preferences.get("sujets_a_eviter"))
    effectifs["consignes"] = nettoyer_liste(preferences.get("consignes"), 15, LONGUEUR_CONSIGNE)
    mesure = (memoire.get("debit_mots_minute") or {}).get(effectifs["vitesse_parole"])
    effectifs["mots_par_minute"] = (int(mesure) if isinstance(mesure, (int, float)) and 100 <= mesure <= 300
                                    else VITESSES[effectifs["vitesse_parole"]][1])
    effectifs["remplissages"] = _remplissages(memoire)
    effectifs["a_approfondir"] = [a for a in memoire.get("a_approfondir") or []
                                  if isinstance(a, dict) and a.get("sujet")][:5]
    effectifs.setdefault("ton", "naturel")
    effectifs.setdefault("locale_preferes", [])
    effectifs.setdefault("locale_a_eviter", [])
    effectifs.setdefault("consignes_rubriques", {})
    effectifs.setdefault("deroule", [{"cle": c, "actif": True} for c in moteur.RUBRIQUES])
    effectifs.setdefault("config_bot", None)
    return effectifs


def _borne(valeur: Any, minimum: float, maximum: float, defaut: float) -> float:
    try:
        return max(minimum, min(maximum, float(valeur)))
    except (TypeError, ValueError):
        return defaut


def effectifs_depuis_bot(reglages: dict, memoire: dict, config: dict) -> dict[str, Any]:
    """Réglages tenus par le bot (Cloudflare) : ils remplacent les préférences
    de reglages.toml ; reglages.toml garde la partie technique (modèles, MP3…)."""
    e = reglages_effectifs(reglages, {**memoire, "preferences": {}, "a_approfondir": []})
    f, v = config.get("format") or {}, config.get("voix") or {}
    ag, ac = config.get("agenda") or {}, config.get("actus") or {}
    e["duree_minutes"] = _borne(f.get("duree_minutes"), 2, 12, e["duree_minutes"])
    e["nombre_sujets"] = int(_borne(f.get("nombre_sujets"), 1, 10, e["nombre_sujets"]))
    e["ton"] = f.get("ton") if f.get("ton") in TONS else "naturel"
    if v.get("vitesse") in VITESSES:
        e["vitesse_parole"] = v["vitesse"]
    e["tutoiement"] = bool(v.get("tutoiement", e["tutoiement"]))
    e["prenom_auditeur"] = str(v.get("prenom") or e.get("prenom_auditeur") or "").strip()
    # Le bot envoie les animateurs du jour (selon le jour, au hasard…) : un ou deux.
    animateurs = v.get("animateurs")
    if (isinstance(animateurs, list) and len(animateurs) in (1, 2)
            and all(isinstance(a, dict) and str(a.get("nom", "")).strip() and str(a.get("voix", "")).strip() for a in animateurs)
            and len({identifiant(str(a["nom"])) for a in animateurs}) == len(animateurs)):
        e["animateurs"] = [{"nom": str(a["nom"]).strip(), "voix": str(a["voix"]).strip()} for a in animateurs]
    e["jours_agenda"] = int(_borne(ag.get("jours"), 1, 31, e["jours_agenda"]))
    e["horizon_prochain_evenement_jours"] = max(e["jours_agenda"], int(_borne(ag.get("horizon"), 7, 365, e["horizon_prochain_evenement_jours"])))
    e["inclure_notes_agenda"] = bool(ag.get("notes", e["inclure_notes_agenda"]))
    e["jours_deplacements"] = int(_borne(ag.get("jours_deplacements"), 1, 60, e["jours_deplacements"])) if ag.get("deplacements", True) else 0
    e["max_deplacements"] = int(_borne(ag.get("max_deplacements"), 1, 4, 2))
    e["agendas_exclus"] = [str(x) for x in ag.get("exclus") or []][:20]
    e["ville_habituelle"] = str(ac.get("ville") or e.get("ville_habituelle") or "").strip()
    # Actualités globales et Actu locale se règlent pareil : thèmes, âge des nouvelles, sujets, articles lus.
    e["sujets_preferes"] = nettoyer_liste(ac.get("sujets_preferes"))
    e["sujets_a_eviter"] = nettoyer_liste(ac.get("sujets_a_eviter"))
    # Les flux des Actualités globales : ceux cochés dans leur fiche, parmi tous les flux
    # (avant 2026-10-29.2 : la liste « actus.flux » des médias).
    tous_flux = (config.get("sources") or {}).get("flux") or []
    if isinstance(ac.get("flux_lus"), list):
        lus = set(ac["flux_lus"])
        e["flux"] = [x for x in tous_flux if isinstance(x, dict) and x.get("id") in lus and str(x.get("url", "")).startswith("http")]
    elif isinstance(ac.get("flux"), list):
        e["flux"] = [x for x in ac["flux"] if isinstance(x, dict) and str(x.get("url", "")).startswith("http")]
    e["fraicheur_heures"] = _borne(ac.get("fraicheur_heures"), 6, 168, e["fraicheur_heures"])
    e["articles_actus"] = int(_borne(ac.get("articles"), 5, 60, 30))
    # Les articles lus se répartissent entre les médias.
    e["articles_par_flux"] = max(2, -(-e["articles_actus"] // max(1, len(e.get("flux") or []))))
    e["locale_sujets"] = int(_borne(ac.get("locale_sujets"), 1, 5, 2))
    e["locale_articles"] = int(_borne(ac.get("locale_articles"), 1, 10, 3))
    e["locale_fraicheur_heures"] = _borne(ac.get("locale_fraicheur_heures"), 6, 336, 168)
    e["locale_preferes"] = nettoyer_liste(ac.get("locale_preferes"))
    e["locale_a_eviter"] = nettoyer_liste(ac.get("locale_a_eviter"))
    e["locale_pause_deplacement"] = bool(ac.get("locale_pause_deplacement", False))
    e["consignes"] = nettoyer_liste(config.get("consignes"), 20, LONGUEUR_CONSIGNE)
    # Ce que lisent les rubriques fournies : leurs agendas (Agenda, Mes déplacements), leurs flux (Actu locale, À creuser).
    integrees = config.get("sources_integrees") if isinstance(config.get("sources_integrees"), dict) else {}
    e["sources_integrees"] = {cle: [str(x) for x in integrees.get(cle) or [] if isinstance(x, str)][:30]
                              for cle in ("agenda", "deplacements", "actu_locale", "approfondissements")}
    rubriques = config.get("consignes_rubriques") if isinstance(config.get("consignes_rubriques"), dict) else {}
    e["consignes_rubriques"] = {cle: liste for cle in moteur.RUBRIQUES
                                if (liste := nettoyer_liste(rubriques.get(cle), 20, LONGUEUR_CONSIGNE))}
    envoye = str((memoire.get("dernier_episode") or {}).get("envoye_le", ""))
    e["a_approfondir"] = [a for a in config.get("a_approfondir") or []
                          if isinstance(a, dict) and a.get("sujet") and str(a.get("demande_le", "")) > envoye][:5]
    mesure = (memoire.get("debit_mots_minute") or {}).get(e["vitesse_parole"])
    e["mots_par_minute"] = (int(mesure) if isinstance(mesure, (int, float)) and 100 <= mesure <= 300
                            else VITESSES[e["vitesse_parole"]][1])
    e["remplissages"] = _remplissages(memoire)
    deroule = config.get("deroule")
    e["deroule"] = deroule if isinstance(deroule, list) and deroule else [{"cle": c, "actif": True} for c in moteur.RUBRIQUES]
    e["config_bot"] = config
    return e


def evenements_choisis(evenements: list, choix: list[str] | None) -> list:
    """Les événements des agendas qu'une rubrique fournie lit (« agenda » ou rien : tous)."""
    ids = {c.split(":", 1)[1] for c in choix or [] if str(c).startswith("agenda:")}
    return [e for e in evenements if not ids or getattr(e, "agenda", "") in ids]


def articles_de_flux(effectifs: dict, choix: list[str] | None, maintenant: dt.datetime, heures: float,
                     maximum: int = 8) -> list:
    """Les articles récents des flux qu'une rubrique fournie a cochés (Actu locale, À creuser)."""
    ids = {c.split(":", 1)[1] for c in choix or [] if str(c).startswith("flux:")}
    if not ids:
        return []
    seuil = maintenant.astimezone(dt.timezone.utc) - dt.timedelta(hours=heures)
    articles = []
    for flux in ((effectifs.get("config_bot") or {}).get("sources") or {}).get("flux") or []:
        if not isinstance(flux, dict) or flux.get("id") not in ids or not str(flux.get("url", "")).startswith("http"):
            continue
        try:
            trouves = lire_flux(telecharger(flux["url"], 20, essais=2), str(flux.get("nom") or ""), maximum, seuil)
            journal(f"Flux « {flux.get('nom', '?')} » : {len(trouves)} article(s).")
            lectures.noter(f"url:{flux['url']}", True, compter_articles(len(trouves)))
            articles += trouves
        except Exception as erreur:
            journal(f"Flux « {flux.get('nom', '?')} » ignoré : {erreur}")
            lectures.noter(f"url:{flux['url']}", False, raison_echec(erreur))
    return articles


def parle_de(article, sujet: str) -> bool:
    """Un article d'un flux qui parle d'un sujet à creuser : la moitié de ses mots (4 lettres et plus) s'y retrouvent."""
    mots = [m for m in re.findall(r"\w+", sans_accents(sujet.lower())) if len(m) >= 4]
    texte = sans_accents(f"{article.titre} {article.resume}".lower())
    return bool(mots) and sum(m in texte for m in mots) >= max(1, (len(mots) + 1) // 2)


def rubrique_active(effectifs: dict, cle_rubrique: str) -> bool:
    return any(r.get("cle") == cle_rubrique and r.get("actif", True) for r in effectifs.get("deroule") or [])


# ───────────────────────────────── agenda ───────────────────────────────────

@dataclass
class Evenement:
    titre: str
    debut: dt.datetime
    fin: dt.datetime | None
    journee_entiere: bool
    lieu: str = ""
    note: str = ""
    agenda: str = ""          # identifiant de l'agenda d'où il vient (identifiant_agenda)


def vers_local(valeur: dt.date | dt.datetime, fuseau: ZoneInfo) -> dt.datetime:
    if isinstance(valeur, dt.datetime):
        if valeur.tzinfo is None:          # heure « flottante » : heure locale
            return valeur.replace(tzinfo=fuseau)
        return valeur.astimezone(fuseau)
    return dt.datetime.combine(valeur, dt.time.min, tzinfo=fuseau)


def annuel_dans_son_mois(calendrier) -> None:
    """« Chaque année le 4 » sans mois (FREQ=YEARLY;BYMONTHDAY=4, écrit ainsi par Google Agenda) :
    les agendas le comprennent comme le mois de début, la lecture stricte de la norme comme
    le 4 de chaque mois. On ajoute le mois de début (BYMONTH) pour garder une fois par an."""
    for evenement in calendrier.walk("VEVENT"):
        debut = evenement.get("DTSTART")
        regles = evenement.get("RRULE")
        if debut is None or regles is None:
            continue
        for regle in regles if isinstance(regles, list) else [regles]:
            if ([str(f).upper() for f in regle.get("FREQ") or []] == ["YEARLY"] and regle.get("BYMONTHDAY")
                    and not any(regle.get(c) for c in ("BYMONTH", "BYWEEKNO", "BYYEARDAY"))):
                regle["BYMONTH"] = [debut.dt.month]


def lire_evenements(contenu: bytes, fuseau: ZoneInfo, debut: dt.datetime,
                    fin: dt.datetime, avec_notes: bool = True) -> list[Evenement]:
    calendrier = icalendar.Calendar.from_ical(contenu)
    calendrier = x_wr_timezone.to_standard(calendrier)
    annuel_dans_son_mois(calendrier)
    requete = recurring_ical_events.of(calendrier, skip_bad_series=True)
    evenements: list[Evenement] = []
    for composant in requete.between(debut, fin):
        if str(composant.get("STATUS", "")).upper() == "CANCELLED":
            continue
        propriete_debut = composant.get("DTSTART")
        if propriete_debut is None:
            continue
        brut_debut = propriete_debut.dt
        journee_entiere = not isinstance(brut_debut, dt.datetime)
        brut_fin = composant.get("DTEND").dt if composant.get("DTEND") is not None else None
        if brut_fin is None and composant.get("DURATION") is not None:
            brut_fin = brut_debut + composant.get("DURATION").dt
        note = ""
        if avec_notes:
            note = tronquer(nettoyer_html(str(composant.get("DESCRIPTION", "") or "")), 160)
            note = re.sub(r"https?://\S+", "(lien)", note)
        evenements.append(Evenement(
            titre=nettoyer_html(str(composant.get("SUMMARY", "") or "")) or "(sans titre)",
            debut=vers_local(brut_debut, fuseau),
            fin=vers_local(brut_fin, fuseau) if brut_fin is not None else None,
            journee_entiere=journee_entiere,
            lieu=tronquer(nettoyer_html(str(composant.get("LOCATION", "") or "")), 100),
            note=note,
        ))
    return evenements


AGENDAS_VUS: list[dict] = []     # agendas configurés à ce lancement : {id, nom, nb[, illisible, erreur]} (envoyés au bot)
AGENDA_APERCU: list[dict] = []   # 14 prochains jours, tous agendas : aperçu dans l'application


def identifiant_agenda(url: str) -> str:
    """Identifiant stable d'un agenda, sans révéler son adresse secrète."""
    return hashlib.sha256(("agenda:" + url.strip()).encode()).hexdigest()[:10]


def nom_agenda(contenu: bytes, url: str, numero: int) -> str:
    """Nom d'un agenda : celui que donne le fichier (X-WR-CALNAME), sinon le service."""
    texte = contenu[:20000].decode("utf-8", "replace")
    trouve = re.search(r"^X-WR-CALNAME[^:\n]*:(.+?)\r?$", texte, re.M)
    nom = trouve.group(1).strip().replace("\\,", ",") if trouve else ""
    if not nom:
        hote = (re.search(r"//([^/]+)/", url.replace("webcal://", "https://")) or [None, ""])[1].lower()
        nom = ("Google Agenda" if "google" in hote else "Outlook" if ("outlook" in hote or "office" in hote or "live.com" in hote)
               else hote or f"Agenda {numero}")
    return nom[:60]


def lire_agendas(urls: list[str], reglages: dict, maintenant: dt.datetime,
                 horizon_jours: int, recents: list[Evenement] | None = None) -> tuple[list[Evenement], list[str]]:
    """Les événements d'aujourd'hui à l'horizon (et ceux déjà en cours). Avec « recents », on y range
    aussi ceux des JOURS_RECENTS derniers jours, finis avant aujourd'hui (l'aller d'un voyage en cours)."""
    fuseau = maintenant.tzinfo
    debut = debut_du_jour(maintenant)
    fin = debut + dt.timedelta(days=horizon_jours)
    lu_depuis = debut - dt.timedelta(days=JOURS_RECENTS) if recents is not None else debut
    evenements: list[Evenement] = []
    problemes: list[str] = []
    exclus = set(reglages.get("agendas_exclus") or [])
    AGENDAS_VUS.clear()
    AGENDA_APERCU.clear()
    fin_apercu = debut + dt.timedelta(days=14)
    for numero, url in enumerate(urls, 1):
        try:
            contenu = telecharger(url)
            trouves = lire_evenements(contenu, fuseau, lu_depuis, fin,
                                      reglages["inclure_notes_agenda"])
            identifiant_a = identifiant_agenda(url)
            for ev in trouves:
                ev.agenda = identifiant_a
            passes = [ev for ev in trouves if ev.debut < debut and (ev.fin or ev.debut) <= debut]
            trouves = [ev for ev in trouves if not (ev.debut < debut and (ev.fin or ev.debut) <= debut)]
            AGENDAS_VUS.append({"id": identifiant_a, "nom": nom_agenda(contenu, url, numero), "nb": len(trouves)})
            for ev in trouves:
                if ev.debut < fin_apercu and len(AGENDA_APERCU) < 120:
                    AGENDA_APERCU.append({"agenda": identifiant_a, "titre": ev.titre[:80], "debut": ev.debut.isoformat(timespec="minutes"),
                                          "fin": ev.fin.isoformat(timespec="minutes") if ev.fin else None,
                                          "journee": ev.journee_entiere, "lieu": (ev.lieu or "")[:60]})
            if identifiant_a in exclus:
                journal(f"Agenda {numero} ({AGENDAS_VUS[-1]['nom']}) : ignoré (désactivé dans le bot).")
                continue
            journal(f"Agenda {numero} : {len(trouves)} événement(s) sur {horizon_jours} jour(s).")
            evenements.extend(trouves)
            if recents is not None:
                recents.extend(passes)
        except Exception as erreur:  # un agenda illisible ne bloque pas l'épisode
            journal(f"Agenda {numero} illisible : {erreur}")
            problemes.append(f"agenda {numero} inaccessible")
            # Il reste dans la liste du bot, marqué illisible : un agenda configuré n'en disparaît jamais.
            identifiant_a = identifiant_agenda(url)
            if not any(a["id"] == identifiant_a for a in AGENDAS_VUS):
                AGENDAS_VUS.append({"id": identifiant_a, "nom": nom_agenda(b"", url, numero), "nb": 0,
                                    "illisible": True, "erreur": str(erreur)[:160]})
    # Doublons possibles si un même événement figure dans deux agendas.
    vus, uniques = set(), []
    for evenement in sorted(evenements, key=lambda e: (e.debut, not e.journee_entiere)):
        cle = (evenement.titre.lower(), evenement.debut)
        if cle not in vus:
            vus.add(cle)
            uniques.append(evenement)
    return uniques, problemes


def dernier_jour(evenement: Evenement) -> dt.date:
    if evenement.fin is None or evenement.fin <= evenement.debut:
        return evenement.debut.date()
    return max(evenement.debut.date(), (evenement.fin - dt.timedelta(seconds=1)).date())


def decrire_evenement(evenement: Evenement, jour: dt.date) -> str:
    if evenement.journee_entiere:
        fin = dernier_jour(evenement)
        if fin > evenement.debut.date() or evenement.debut.date() < jour:
            en_cours = " (déjà commencé)" if evenement.debut.date() < jour else ""
            quand = (f"du {date_longue(evenement.debut.date(), False)} au "
                     f"{date_longue(fin, False)}, journées entières{en_cours}")
        else:
            quand = "toute la journée"
    else:
        quand = f"à {heure_parlee(evenement.debut)}"
        if evenement.fin is not None and evenement.fin > evenement.debut:
            if evenement.fin.date() == evenement.debut.date():
                quand = f"de {heure_parlee(evenement.debut)} à {heure_parlee(evenement.fin)}"
            else:
                quand = (f"de {heure_parlee(evenement.debut)} jusqu'au "
                         f"{date_longue(evenement.fin.date(), False)} à {heure_parlee(evenement.fin)}")
    ligne = f"- {quand} : {evenement.titre}"
    if evenement.lieu:
        ligne += f" — lieu : {evenement.lieu}"
    if evenement.note:
        ligne += f" — note : {evenement.note}"
    return ligne


def quand_court(evenement: Evenement) -> str:
    jour = date_longue(evenement.debut.date(), False)
    fin = dernier_jour(evenement)
    if fin > evenement.debut.date():
        return f"du {jour} au {date_longue(fin, False)}"
    if evenement.journee_entiere:
        return f"le {jour}"
    return f"le {jour} à {heure_parlee(evenement.debut)}"


def resumer_agenda(evenements: list[Evenement], maintenant: dt.datetime,
                   prochain: Evenement | None = None, horizon: int = 0) -> str:
    aujourd_hui = maintenant.date()
    if not evenements:
        if prochain is None:
            return f"Aucun événement dans l'agenda pour les {horizon} prochains jours."
        ecart = (prochain.debut.date() - aujourd_hui).days
        dans = f"dans {ecart} jour{'s' if ecart > 1 else ''}"
        return ("Rien de prévu dans les prochains jours.\n\n"
                f"PROCHAIN ÉVÉNEMENT ({dans}, {date_longue(prochain.debut.date())}) :\n"
                + decrire_evenement(prochain, prochain.debut.date()))
    par_jour: dict[dt.date, list[Evenement]] = {}
    for evenement in evenements:
        jour = max(evenement.debut.date(), aujourd_hui)
        par_jour.setdefault(jour, []).append(evenement)
    lignes: list[str] = []
    if aujourd_hui not in par_jour:
        lignes += [f"AUJOURD'HUI ({date_longue(aujourd_hui)}) :", "- rien de prévu", ""]
    for jour in sorted(par_jour):
        ecart = (jour - aujourd_hui).days
        etiquette = {0: "AUJOURD'HUI", 1: "DEMAIN"}.get(ecart, "PLUS TARD")
        lignes.append(f"{etiquette} ({date_longue(jour)}) :")
        lignes += [decrire_evenement(e, jour) for e in par_jour[jour]]
        lignes.append("")
    return "\n".join(lignes).strip()


# ─────────────────────────────── actualités ─────────────────────────────────

@dataclass
class Article:
    titre: str
    resume: str
    lien: str
    source: str
    date: dt.datetime | None = None
    numero: int = 0
    etiquette: str = ""
    section: str = ""          # où l'article sert dans l'épisode (pour ranger les sources)


def lire_flux(contenu: bytes, nom_flux: str, maximum: int,
              seuil: dt.datetime | None) -> list[Article]:
    flux = feedparser.parse(contenu)
    if not flux.entries:
        raise ErreurPodcast("flux vide ou illisible")
    nom = nom_flux or nettoyer_html(flux.feed.get("title", "")) or "?"
    articles: list[Article] = []
    for entree in flux.entries:
        titre = nettoyer_html(entree.get("title", ""))
        if not titre:
            continue
        source = nom
        origine = entree.get("source")
        if isinstance(origine, dict) and origine.get("title"):
            source = nettoyer_html(origine["title"])
            titre = re.sub(rf"\s+[-–—]\s+{re.escape(source)}\s*$", "", titre)
        moment = entree.get("published_parsed") or entree.get("updated_parsed")
        date = dt.datetime(*moment[:6], tzinfo=dt.timezone.utc) if moment else None
        if seuil is not None and date is not None and date < seuil:
            continue
        if FIN_ACTUS is not None and (date is None or date >= FIN_ACTUS):
            continue                         # rattrapage : rien d'après le jour de l'épisode
        resume = nettoyer_html(entree.get("summary", "") or entree.get("description", ""))
        if cle_titre(resume).startswith(cle_titre(titre)[:40]):
            resume = ""                      # résumé qui ne fait que répéter le titre
        articles.append(Article(titre=titre, resume=tronquer(resume, 350),
                                lien=entree.get("link", ""), source=source, date=date))
        if len(articles) >= maximum:
            break
    return articles


def lire_actualites(reglages: dict, maintenant: dt.datetime
                    ) -> tuple[list[Article], list[str]]:
    seuil = maintenant.astimezone(dt.timezone.utc) - dt.timedelta(
        hours=float(reglages["fraicheur_heures"]))
    articles: list[Article] = []
    problemes: list[str] = []
    for flux in reglages["flux"]:
        url = flux.get("url", "") if isinstance(flux, dict) else str(flux)
        nom = flux.get("nom", "") if isinstance(flux, dict) else ""
        if not url:
            continue
        try:
            trouves = lire_flux(telecharger(url, 20), nom,
                                int(reglages["articles_par_flux"]), seuil)
            journal(f"Flux « {nom or masquer(url)} » : {len(trouves)} article(s).")
            lectures.noter(f"url:{url}", True, compter_articles(len(trouves)))
            articles.extend(trouves)
        except Exception as erreur:
            journal(f"Flux « {nom or masquer(url)} » ignoré : {erreur}")
            lectures.noter(f"url:{url}", False, raison_echec(erreur))
            problemes.append(nom or masquer(url))
    return articles, problemes


def lire_flux_specialise(flux: dict, maintenant: dt.datetime, vus: set[str] | None = None,
                         titres: list[str] | None = None, jours: int = 7, maximum: int = 6) -> list[Article]:
    """Articles récents (7 jours) d'un flux spécialisé, sans ceux déjà racontés."""
    url = str(flux.get("url") or "")
    nom = str(flux.get("nom") or "")
    if not url.startswith("http"):
        return []
    seuil = maintenant.astimezone(dt.timezone.utc) - dt.timedelta(days=jours)
    try:
        articles = lire_flux(telecharger(url, 20, essais=2), nom, maximum * 2, seuil)
        lectures.noter(f"url:{url}", True, compter_articles(len(articles)))
    except Exception as erreur:
        journal(f"Flux spécialisé « {nom or masquer(url)} » ignoré : {erreur}")
        lectures.noter(f"url:{url}", False, raison_echec(erreur))
        return []
    gardes = garder_nouveaux(articles, set() if vus is None else vus, maximum)
    if titres is not None:
        titres.extend(a.titre for a in gardes)
    journal(f"Flux spécialisé « {nom or masquer(url)} » : {len(gardes)} article(s).")
    return gardes


def periode_recherche(heures: float) -> str:
    """Âge maximum d'une recherche Google Actualités (« when: ») : en jours s'il tombe juste, sinon en heures."""
    return f"{round(heures / 24)}d" if heures >= 48 and round(heures) % 24 == 0 else f"{max(1, round(heures))}h"


def chercher_actus(requete: str, reglages: dict, maintenant: dt.datetime,
                   maximum: int, jours: float = 7, heures: float | None = None) -> list[Article]:
    """Recherche Google Actualités (flux RSS public) sur un sujet ou un lieu, parmi les
    nouvelles de moins de « jours » jours (ou de moins de « heures » heures)."""
    if not reglages.get("recherches_actus") or not requete.strip():
        return []
    heures = float(heures) if heures else float(jours) * 24
    langue = str(reglages["langue_actus"])
    pays = str(reglages["pays_actus"])
    if FIN_ACTUS is not None:          # rattrapage : les nouvelles de ces jours-là, pas d'aujourd'hui
        debut_periode = (FIN_ACTUS - dt.timedelta(hours=heures)).date()
        borne = f"after:{debut_periode - dt.timedelta(days=1)} before:{FIN_ACTUS.date()}"
    else:
        borne = f"when:{periode_recherche(heures)}"
    url = URL_RECHERCHE.format(requete=quote_plus(f"{requete} {borne}"), langue=langue, pays=pays)
    seuil = maintenant.astimezone(dt.timezone.utc) - dt.timedelta(hours=heures)
    try:
        contenu = telecharger(url, 20, essais=2)
    except Exception as erreur:
        journal(f"Recherche « {requete} » impossible : {erreur}")
        lectures.noter("service:actus", False, raison_echec(erreur))
        return []
    try:
        articles = lire_flux(contenu, "Google Actualités", maximum, seuil)
    except ErreurPodcast as erreur:
        if b"<rss" in contenu[:2000]:       # réponse normale, mais rien sur ce sujet : pas une panne
            journal(f"Recherche « {requete} » : aucun article.")
            lectures.noter("service:actus", True)
        else:
            journal(f"Recherche « {requete} » sans résultat : {erreur}")
            lectures.noter("service:actus", False, "Google a répondu par une page au lieu des articles")
        return []
    journal(f"Recherche « {requete} » : {len(articles)} article(s).")
    lectures.noter("service:actus", True, f"recherche « {requete[:60]} » : {compter_articles(len(articles))}")
    return articles


def compter_articles(nombre: int) -> str:
    return f"{nombre} article{'s' if nombre > 1 else ''}"


def raison_echec(erreur: Exception) -> str:
    """L'erreur d'une lecture, en clair et sans adresse."""
    texte = str(erreur)
    statut = re.search(r"HTTP (\d{3})", texte)
    if statut:
        code = int(statut.group(1))
        return {429: "le site limite les questions (erreur 429), trop de demandes",
                403: "le site refuse l'accès (erreur 403)", 404: "adresse introuvable (erreur 404)"}.get(
                    code, f"le site répond par une erreur {code}")
    if "Timeout" in texte:
        return "le site ne répond pas (délai dépassé)"
    if "ConnectionError" in texte:
        return "le site est injoignable"
    if "vide ou illisible" in texte:
        return "le flux est vide ou illisible"
    return re.sub(r"https?://\S+", "…", texte)[:160]


def garder_nouveaux(articles: list[Article], vus: set[str], maximum: int | None = None) -> list[Article]:
    """Retire les doublons (même sujet déjà retenu ailleurs, ou déjà raconté ces derniers
    jours), puis garde au plus « maximum » articles."""
    gardes = []
    for article in articles:
        if maximum is not None and len(gardes) >= maximum:
            break
        cle = cle_titre(article.titre)
        if cle and not deja_vu(cle, vus):
            vus.add(cle)
            gardes.append(article)
    return gardes


# Une recherche lit plus d'articles qu'il n'en faut : ceux déjà racontés sont écartés,
# il en reste assez de nouveaux.
def lus_pour(gardes: int) -> int:
    return max(12, 3 * gardes)


def ligne_article(article: Article, maintenant: dt.datetime) -> str:
    age = ""
    if article.date is not None:
        heures = (maintenant - article.date).total_seconds() / 3600
        if heures < 1:
            age = " (il y a moins d'une heure)"
        elif heures < 48:
            age = f" (il y a {round(heures)} h)"
        else:
            age = f" (il y a {round(heures / 24)} jours)"
    ligne = f"[{article.numero}] {article.source}{age} — {article.titre}"
    if article.etiquette:
        ligne += f" ({article.etiquette})"
    if article.resume:
        ligne += f" : {article.resume}"
    return ligne


def resumer_actualites(articles: list[Article], maintenant: dt.datetime) -> str:
    if not articles:
        return "Aucune actualité n'a pu être récupérée ce matin."
    return "\n".join(ligne_article(a, maintenant) for a in articles)


# ─────────────────────────────── API Gemini ─────────────────────────────────

def message_erreur(reponse: requests.Response) -> str:
    try:
        return str(reponse.json().get("error", {}).get("message") or reponse.text)[:600]
    except ValueError:
        return reponse.text[:600]


# Les serveurs gratuits de Gemini saturent parfois quelques minutes : au lieu
# d'insister sur un modèle muet, on passe au suivant, puis on refait un tour
# complet après une pause. L'exécution doit finir avant ECHEANCE (time.monotonic).
PAUSES_ENTRE_TOURS = (60, 180)
ECHEANCE: float | None = None


def temps_restant() -> float:
    return float("inf") if ECHEANCE is None else ECHEANCE - time.monotonic()


RESERVE_SECOURS = 300      # secondes gardées pour les modèles légers (et la voix) quand les principaux insistent
DUREE_EXECUTION = 45 * 60  # temps donné à un épisode, avant le délai du workflow (50 min)
TOURS_EPISODE = 30         # tours sur les modèles principaux pour l'épisode : c'est le temps qui arrête


@contextlib.contextmanager
def reserver_temps(secondes: float):
    """Le temps d'un bloc, l'échéance est avancée de `secondes` : ce qui reste est gardé pour la suite."""
    global ECHEANCE
    ancienne = ECHEANCE
    if ECHEANCE is not None:
        ECHEANCE -= secondes
    try:
        yield
    finally:
        ECHEANCE = ancienne


def attente_conseillee(reponse: requests.Response) -> float | None:
    """Délai conseillé par l'API après un refus (429), en secondes, s'il est indiqué."""
    trouve = (re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', reponse.text)
              or re.search(r"retry in (\d+(?:\.\d+)?)\s*s", reponse.text, re.IGNORECASE))
    if trouve:
        return float(trouve.group(1))
    entete = str(reponse.headers.get("Retry-After", ""))
    return float(entete) if entete.isdigit() else None


def appeler_gemini(corps: dict, cle: str, delai: int) -> dict:
    """Un appel à l'API Interactions. Une seule nouvelle tentative sur le même
    modèle, et seulement si elle a des chances d'aboutir vite."""
    for essai in range(2):
        try:
            reponse = requests.post(
                URL_GEMINI, json=corps, timeout=(20, delai),
                headers={"x-goog-api-key": cle, "Content-Type": "application/json"})
        except requests.ReadTimeout:
            raise Surcharge(f"pas de réponse au bout de {delai} s") from None
        except requests.RequestException as erreur:
            if essai == 1:
                raise Surcharge(f"API Gemini injoignable ({type(erreur).__name__})") from None
            time.sleep(10)
            continue

        if reponse.status_code == 200:
            donnees = reponse.json()
            if donnees.get("status") == "failed":
                raise Surcharge(f"Gemini a échoué : {str(donnees.get('errors'))[:200]}")
            return donnees

        message = message_erreur(reponse)
        brut = reponse.text
        if "API_KEY_INVALID" in brut or "API key not valid" in brut:
            raise ErreurPodcast("La clé Gemini est refusée : vérifie-la dans l'application (Réglages › Gemini) ou dans le secret GEMINI_API_KEY.")
        if reponse.status_code == 429:
            if "PerDay" in brut or "per day" in brut.lower() or "limit: 0" in brut:
                raise QuotaEpuise(f"quota gratuit du jour atteint ({message[:150]})")
            attente = attente_conseillee(reponse)
            if essai == 0 and attente is not None and attente <= 65:
                time.sleep(attente + 1)
                continue
            quotas = sorted(set(re.findall(r'"quota(?:Id|Metric)"\s*:\s*"([^"]+)"', brut)))
            detail = f" ; quota visé : {', '.join(quotas)}" if quotas else " ; Google ne précise pas quel quota"
            raise Refus(f"refusé ({message[:150]}{detail})")
        if reponse.status_code >= 500:
            if essai == 0:
                time.sleep(15)
                continue
            raise Surcharge(f"service Gemini indisponible (HTTP {reponse.status_code})")
        if reponse.status_code == 404 or (
                "model" in message.lower()
                and re.search(r"not found|not supported|unknown|not available|unavailable",
                              message.lower())):
            raise ModeleIndisponible(message)
        if reponse.status_code in (401, 403):
            raise ErreurPodcast(f"Accès refusé par Gemini (HTTP {reponse.status_code}) : {message}")
        raise RequeteRefusee(f"HTTP {reponse.status_code} : {message}")
    raise Surcharge("API Gemini : échec après deux tentatives")


def appeler_avec_repli(corps: dict, modeles: list[str], cle: str, delai: int,
                       tours: int = 3, adapter=None) -> tuple[dict, str]:
    """Essaie les modèles dans l'ordre. Quota du jour épuisé, refus du compte (429) ou modèle inconnu :
    il est écarté pour la suite. Surcharge du serveur (503, pas de réponse) : tour suivant après une pause.
    `adapter(modele, corps)` ajuste la requête au modèle (longueur demandée, par exemple)."""
    erreurs: dict[str, str] = {}
    for tour in range(tours):
        if tour:
            pause = PAUSES_ENTRE_TOURS[min(tour, len(PAUSES_ENTRE_TOURS)) - 1]
            if not modeles or temps_restant() < pause + 90:
                break
            journal(f"Gemini est surchargé : nouvel essai dans {pause} s.")
            time.sleep(pause)
        for modele in list(modeles):
            if temps_restant() < 60:
                break
            delai_effectif = int(min(delai, max(30, temps_restant() - 30)))
            try:
                corps_modele = adapter(modele, corps) if adapter else corps
                return appeler_gemini({**corps_modele, "model": modele}, cle, delai_effectif), modele
            except Refus as erreur:          # inutile d'user le quota en insistant
                journal(f"Modèle {modele} refuse : {erreur}")
                erreurs[modele] = str(erreur)
                modeles.remove(modele)
            except Surcharge as erreur:
                journal(f"Modèle {modele} surchargé : {erreur}")
                erreurs[modele] = str(erreur)
            except ModeleIndisponible as erreur:
                journal(f"Modèle {modele} indisponible : {erreur}")
                erreurs[modele] = str(erreur)
                modeles.remove(modele)       # inutile de le réessayer
    detail = " | ".join(f"{m} : {e}" for m, e in erreurs.items()) or "aucun modèle disponible"
    raise ErreurPodcast("Aucun modèle Gemini n'a répondu. " + detail)


def appeler_avec_variantes(variantes: list[dict], modeles: list[str], cle: str,
                           delai: int, etat: dict | None = None,
                           tours: int = 3, adapter=None) -> tuple[dict, str]:
    """Envoie la requête complète, puis des versions simplifiées si l'API refuse
    un paramètre (l'API évolue vite : on reste robuste)."""
    depart = etat.get("variante", 0) if etat is not None else 0
    derniere: Exception | None = None
    for index in range(depart, len(variantes)):
        try:
            resultat = appeler_avec_repli(variantes[index], modeles, cle, delai, tours, adapter)
            if etat is not None:
                etat["variante"] = index
            return resultat
        except RequeteRefusee as erreur:
            derniere = erreur
            journal(f"Requête refusée ({erreur}) : essai d'une version simplifiée.")
    raise ErreurPodcast(f"Gemini refuse la requête : {derniere}")


def contenus_produits(reponse: dict) -> list[dict]:
    blocs = []
    for etape in reponse.get("steps") or []:
        if etape.get("type") == "model_output":
            blocs += [c for c in etape.get("content") or [] if isinstance(c, dict)]
    return blocs


def extraire_texte(reponse: dict) -> str:
    textes = [c["text"] for c in contenus_produits(reponse)
              if c.get("type") == "text" and c.get("text")]
    if not textes and isinstance(reponse.get("output_text"), str):
        textes = [reponse["output_text"]]
    if not textes:
        raise ErreurPodcast("Gemini n'a renvoyé aucun texte.")
    return "".join(textes)


def analyser_json(texte: str) -> dict:
    """JSON renvoyé par Gemini. Tolère les retours à la ligne bruts dans les textes
    (strict=False), le texte autour de l'objet et les virgules finales."""
    candidats = [texte]
    debut, fin = texte.find("{"), texte.rfind("}")
    if debut >= 0 and fin > debut:
        candidats.append(texte[debut:fin + 1])
        candidats.append(re.sub(r",\s*([}\]])", r"\1", texte[debut:fin + 1]))
    derniere = None
    for candidat in candidats:
        try:
            resultat = json.loads(candidat, strict=False)
            if isinstance(resultat, dict):
                return resultat
        except json.JSONDecodeError as erreur:
            derniere = erreur
    if debut >= 0:          # deux objets à la suite : on garde le premier complet
        try:
            resultat, _ = json.JSONDecoder(strict=False).raw_decode(texte[debut:])
            if isinstance(resultat, dict):
                return resultat
        except json.JSONDecodeError:
            pass
    coupee = "" if texte.rstrip().endswith("}") else ", coupée avant la fin"
    detail = f"{len(texte)} caractères{coupee}" + (f", « {derniere.msg} » au caractère {derniere.pos}" if derniere else "")
    raise ReponseIllisible(detail)


def demander_json(systeme: str, entree: Any, schema: dict, modeles: list[str], cle: str,
                  reflexion: str | None = None, delai: int = 180,
                  tours: int = 3, adapter=None) -> tuple[dict, str]:
    """Demande une réponse JSON structurée, avec des versions de repli."""
    base: dict[str, Any] = {"system_instruction": systeme, "input": entree, "store": False}
    texte_seul = entree if isinstance(entree, str) else "\n".join(
        c.get("text", "") for c in entree if isinstance(c, dict) and c.get("type") == "text")
    rappel = ("\n\nRéponds uniquement par un objet JSON conforme à ce schéma : "
              + json.dumps(schema, ensure_ascii=False))
    complete: dict[str, Any] = {**base, "response_format": {
        "type": "text", "mime_type": "application/json", "schema": schema}}
    if reflexion:
        complete["generation_config"] = {"thinking_level": reflexion, "max_output_tokens": 32768}
    variantes = [complete]
    if not isinstance(entree, str):        # même contenu, sous forme d'étape
        variantes.append({**complete, "input": [{"type": "user_input", "content": entree}]})
    variantes += [
        {**base, "input": texte_seul + rappel,
         "response_format": {"type": "text", "mime_type": "application/json"}},
        {**base, "input": texte_seul + rappel},
    ]
    reponse, modele = appeler_avec_variantes(variantes, list(modeles), cle, delai, tours=tours, adapter=adapter)
    try:
        return analyser_json(extraire_texte(reponse)), modele
    except ReponseIllisible as erreur:
        # Réponse ratée (souvent coupée ou bouclée) : un autre modèle, en commençant
        # par ceux qui suivent dans la liste (le précédent a peut-être déjà refusé).
        i = modeles.index(modele) if modele in modeles else -1
        autres = [m for m in modeles[i + 1:] + modeles[:max(i, 0)] if m != modele]
        journal(f"Réponse de {modele} illisible ({erreur.detail}) : nouvel essai avec un autre modèle.")
        if not autres or temps_restant() < 150:
            raise ReponseIllisible(f"{modele}, {erreur.detail}") from None
        reponse, second = appeler_avec_variantes(variantes, autres, cle, delai, tours=1, adapter=adapter)
        try:
            return analyser_json(extraire_texte(reponse)), second
        except ReponseIllisible as encore:
            raise ReponseIllisible(encore.detail, f"Gemini a renvoyé deux réponses illisibles ({modele} : {erreur.detail} ; "
                                                  f"{second} : {encore.detail}).") from None


def demander_json_par_niveaux(systeme: str, entree: Any, schema: dict, principaux: list[str], secours: list[str],
                              cle: str, reflexion: str | None = None, delai: int = 180,
                              tours: int = 4, adapter=None) -> tuple[dict, str]:
    """Les modèles principaux d'abord, et on insiste : tant que l'un d'eux est seulement surchargé côté
    serveur (pas de réponse, HTTP 5xx), on refait un tour après une pause. Un refus lié au compte (quota,
    429) l'écarte sans insister. Les modèles légers, qui écrivent plus court, ne servent que si plus aucun
    modèle principal ne répond ; on leur garde alors RESERVE_SECOURS de l'échéance."""
    secours = [m for m in secours if m not in principaux]
    if not principaux:
        return demander_json(systeme, entree, schema, secours, cle, reflexion=reflexion, delai=delai, tours=2, adapter=adapter)
    if not secours:
        return demander_json(systeme, entree, schema, principaux, cle, reflexion=reflexion, delai=delai, tours=tours, adapter=adapter)
    try:
        with reserver_temps(RESERVE_SECOURS):
            return demander_json(systeme, entree, schema, principaux, cle, reflexion=reflexion, delai=delai,
                                 tours=tours, adapter=adapter)
    except ErreurPodcast as erreur:
        journal(f"Aucun modèle principal ne répond ({str(erreur)[:200]}) : on passe aux modèles légers.")
    return demander_json(systeme, entree, schema, secours, cle, reflexion=reflexion, delai=delai, tours=2, adapter=adapter)


# ─────────────────────────────── déplacements ───────────────────────────────

def schema_deplacements() -> dict:
    return {
        "type": "object",
        "properties": {
            "deplacements": {
                "type": "array",
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "properties": {
                        "lieu": {"type": "string"},
                        "pays": {"type": "string"},
                        "quand": {"type": "string"},
                        "nature": {"type": "string", "enum": ["voyage", "rencontre", "sortie"]},
                        "evenement": {"type": "string"},
                        "recherche": {"type": "string"},
                        "du": {"type": "string"},
                        "au": {"type": "string"},
                        "dans_sa_ville": {"type": "boolean"},
                        "alentours": {"type": "string"},
                    },
                    "required": ["lieu", "pays", "quand", "nature", "evenement", "recherche", "du", "au", "dans_sa_ville",
                                 "alentours"],
                },
            },
        },
        "required": ["deplacements"],
    }


def evoque_un_lieu(evenement: Evenement) -> bool:
    # Un événement sur plusieurs jours (week-end, séjour) est presque toujours un déplacement, même si son
    # titre n'est que « Belfort » : Gemini en juge, on ne l'écarte pas d'avance.
    return bool(evenement.lieu or INDICES_DEPLACEMENT.search(evenement.titre)
                or INDICE_VILLE.search(evenement.titre)
                or dernier_jour(evenement) > evenement.debut.date())


def est_ailleurs(lieu: str, ville: str) -> bool:
    """Le lieu d'un déplacement n'est pas la ville où l'auditeur vit (« Yverdon-les-Bains » = « Yverdon »)."""
    lieu_cle, ville_cle = cle_titre(lieu), cle_titre(ville or "")
    if not lieu_cle:
        return False
    if not ville_cle:
        return True
    return not (lieu_cle in ville_cle or ville_cle in lieu_cle)


def lieu_dans_sa_ville(element: dict, evenements: list[Evenement], ville: str) -> bool:
    """Le lieu inscrit dans l'agenda (ou donné par Gemini) nomme la ville où l'auditeur vit :
    « Théâtre L'Échandole, Yverdon-les-Bains » est chez lui, même si Gemini n'a gardé que « Echandolle »."""
    noyau = re.sub(r"(-| )les(-| )bains$|(-| )sur(-| ).*$", "", cle_titre(ville or "")).strip()
    if len(noyau) < 3:
        return False
    titre = cle_titre(str(element.get("evenement", "")))
    evenement = next((e for e in evenements if titre and cle_titre(e.titre) == titre), None)
    textes = [str(element.get("lieu", "")), str(element.get("recherche", ""))] + ([evenement.lieu or ""] if evenement else [])
    return any(re.search(rf"(^|\W){re.escape(noyau)}(\W|$)", cle_titre(t)) for t in textes)


def _date_iso(texte: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(texte or "").strip()[:10])
    except ValueError:
        return None


def periode_deplacement(element: dict, evenements: list[Evenement]) -> tuple[dt.date | None, dt.date | None]:
    """Premier et dernier jour sur place : ceux donnés par Gemini, sinon ceux de l'événement de l'agenda."""
    du, au = _date_iso(element.get("du")), _date_iso(element.get("au"))
    if du and au and au < du:
        du, au = au, du
    if not du:
        titre = cle_titre(str(element.get("evenement", "")))
        evenement = next((e for e in evenements if titre and cle_titre(e.titre) == titre), None)
        if evenement is not None:
            du, au = evenement.debut.date(), au or dernier_jour(evenement)
    return du, (au or du)


# ─────────────────── sorties du moment autour d'un déplacement ───────────────────
# Les idées d'un déplacement venaient des connaissances de Gemini : des classiques ouverts toute
# l'année. On cherche aussi ce qui se passe pendant le séjour, sur place et aux alentours.
ETIQUETTE_SORTIES = "sortie du moment"
MAX_SORTIES = 6
JOURS_AVANT_SORTIES = 30          # plus loin, les programmes ne sont pas encore publiés
PAYS_TAVILY = {"suisse": "switzerland", "france": "france", "belgique": "belgium", "italie": "italy",
               "allemagne": "germany", "espagne": "spain", "portugal": "portugal", "autriche": "austria",
               "royaume uni": "united kingdom", "pays bas": "netherlands", "luxembourg": "luxembourg"}
MOTS_SORTIES = "exposition OR concert OR spectacle OR festival OR marché OR théâtre OR fête"
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
           "novembre", "décembre"]


def periode_en_mots(du: dt.date, au: dt.date) -> str:
    """« 21 novembre 2026 », « 21 au 23 novembre 2026 », « 30 novembre au 2 décembre 2026 »."""
    if du == au:
        return f"{du.day} {MOIS_FR[du.month - 1]} {du.year}"
    if (du.month, du.year) == (au.month, au.year):
        return f"{du.day} au {au.day} {MOIS_FR[au.month - 1]} {au.year}"
    return f"{du.day} {MOIS_FR[du.month - 1]} au {au.day} {MOIS_FR[au.month - 1]} {au.year}"


def sorties_du_moment(deplacement: dict, effectifs: dict, maintenant: dt.datetime, sources: Sources) -> list[Article]:
    """Expositions, concerts, spectacles, marchés… pendant le séjour, sur place et aux alentours :
    une recherche web (Tavily, si la clé est là et la recherche web pas retirée) et une recherche
    Google Actualités. Rien pour une sortie d'un soir dans sa ville ni pour un séjour lointain."""
    if deplacement.get("chez_lui"):
        return []
    aujourd_hui = maintenant.date()
    du = _date_iso(deplacement.get("du")) or aujourd_hui
    au = _date_iso(deplacement.get("au")) or du
    du = max(du, aujourd_hui)
    if au < du or (du - aujourd_hui).days > JOURS_AVANT_SORTIES:
        return []
    deplacement["periode_sorties"] = periode_en_mots(du, au)
    lieu, alentours = deplacement["lieu"], str(deplacement.get("alentours") or "").strip()
    zone = f"{lieu} {alentours}".strip()
    trouvees: list[Article] = []
    coupees = set((((effectifs.get("config_bot") or {}).get("sources") or {}).get("coupees")) or [])
    if "web" not in coupees:
        pays = PAYS_TAVILY.get(cle_titre(str(deplacement.get("pays") or "")), "")
        requete = f"agenda sorties culturelles événements {zone} {deplacement['periode_sorties']}"
        for r in sources.web(requete, maximum=6, pays=pays).get("resultats", []):
            domaine = urlparse(r["url"]).netloc.removeprefix("www.")
            trouvees.append(Article(titre=r["titre"] or domaine, resume=tronquer(r["contenu"], 350), lien=r["url"],
                                    source=domaine, etiquette=ETIQUETTE_SORTIES))
    for article in chercher_actus(f"{alentours.split(',')[0].strip() or lieu} ({MOTS_SORTIES})", effectifs,
                                  maintenant, 6, 14):
        article.etiquette = ETIQUETTE_SORTIES
        trouvees.append(article)
    if trouvees:
        journal(f"Sorties du moment autour de {lieu} ({deplacement['periode_sorties']}) : {len(trouvees)} piste(s).")
    return trouvees


def reperer_deplacements(evenements: list[Evenement], effectifs: dict, cle: str,
                         maintenant: dt.datetime,
                         prochain: Evenement | None = None,
                         recents: list[Evenement] | None = None) -> list[dict[str, Any]]:
    """Demande à Gemini quels événements à venir sont des voyages, des rencontres
    ou des sorties qui méritent des idées d'activités et les actus du lieu.
    Chacun dit aussi ses dates (« du », « au ») et s'il est « en_cours » : un voyage où l'auditeur
    est aujourd'hui (l'Actu locale peut alors se mettre en pause). Les événements des derniers jours
    (« recents ») aident seulement à savoir qu'il est déjà parti."""
    if effectifs["jours_deplacements"] <= 0:
        return []
    aujourd_hui = maintenant.date()
    limite = debut_du_jour(maintenant) + dt.timedelta(days=effectifs["jours_deplacements"])
    candidats = [e for e in evenements if e.debut < limite and evoque_un_lieu(e)]
    if prochain is not None and prochain not in candidats and evoque_un_lieu(prochain):
        candidats.append(prochain)         # agenda vide : le prochain événement, même lointain
    if not candidats:
        return []
    passes = [e for e in recents or [] if evoque_un_lieu(e)][-15:]
    ville = effectifs.get("ville_habituelle") or "inconnue"
    systeme = f"""Tu repères dans l'agenda de l'auditeur les déplacements et les sorties à venir, pour que son podcast du matin lui propose des idées d'activités, de la culture et les actus du lieu.
Ville où il vit : {ville}.
Retiens au plus deux événements, les plus marquants :
- un voyage ou un séjour ;
- une rencontre ou une sortie dans une autre ville ou région que celle où il vit ;
- ou, dans sa ville, une sortie de loisir dans un lieu précis (concert, spectacle, musée, festival, match, restaurant…).
Ignore les réunions en ligne (Teams, Zoom, Meet…), les rendez-vous de routine (travail, médecin, cours ou sport habituels) et les lieux trop vagues. Si sa ville est inconnue, ne retiens que les voyages explicites (vol, train, hôtel, séjour, vacances, conférence dans une ville…) et les sorties de loisir.
Un voyage déjà commencé (aller passé, hôtel en cours, retour à venir) compte : s'il y en a un, retiens-le toujours. Ne retiens jamais un déplacement déjà terminé.
Un événement sur plusieurs jours (week-end, séjour), même dont le titre n'est qu'un nom de ville, est un déplacement si la ville n'est pas celle où il vit. Si l'auditeur est là-bas aujourd'hui, mets bien « du » et « au » : c'est ce qui change ses actus locales et sa météo.
Pour chacun : le lieu en clair (ville ou région ; pour une sortie dans sa ville, le nom du lieu et la ville), le pays, quand (en toutes lettres, ex. « du jeudi 22 au dimanche 25 octobre »), la nature (voyage, rencontre ou sortie), le titre de l'événement, une requête de recherche d'actualités très simple (en général le nom de la ville ; pour une sortie dans sa ville, le nom du lieu ou de l'artiste), et « du » et « au » : le premier et le dernier jour sur place, au format AAAA-MM-JJ (le même jour pour une sortie ou une rencontre d'un jour ; vides si tu ne peux pas le savoir), et « dans_sa_ville » : vrai si le lieu est dans sa ville ou ses environs immédiats (une salle, un théâtre, un restaurant, un quartier de chez lui), faux s'il part ailleurs, et « alentours » : la ville voisine plus grande ou la région où chercher des sorties culturelles autour du lieu (ex. « Pays de Gex, Ferney-Voltaire, Genève » pour Prévessin-Moëns ; vide pour une grande ville).
S'il n'y a rien de tel, renvoie une liste vide."""
    ligne = lambda e: f"- {quand_court(e)} : {e.titre}" + (f" — lieu : {e.lieu}" if e.lieu else "")
    entree = (f"Aujourd'hui : {date_longue(aujourd_hui)} ({aujourd_hui.isoformat()}).\nÉvénements à venir :\n"
              + "\n".join(ligne(e) for e in candidats[:25]))
    if passes:
        entree += ("\nÉvénements des derniers jours, déjà passés (seulement pour savoir s'il est déjà parti) :\n"
                   + "\n".join(ligne(e) for e in passes))
    try:
        # Deux tours et, au besoin, les modèles principaux : un repérage raté, c'est les actus et la météo de
        # chez lui pendant un voyage.
        modeles = list(dict.fromkeys(list(effectifs["modeles_rapides"]) + list(effectifs.get("modeles_texte") or [])))
        resultat, _ = demander_json(systeme, entree, schema_deplacements(), modeles, cle, delai=120, tours=2)
    except ErreurPodcast as erreur:
        journal(f"Repérage des déplacements impossible : {erreur}")
        return []
    deplacements = []
    for element in resultat.get("deplacements") or []:
        if not isinstance(element, dict) or not str(element.get("lieu", "")).strip():
            continue
        deplacement: dict[str, Any] = {cle: str(element.get(cle, "")).strip()[:120] for cle in
                                       ("lieu", "pays", "quand", "nature", "evenement", "recherche", "alentours")}
        du, au = periode_deplacement(element, candidats + passes)
        if au and au < aujourd_hui:
            continue                       # déjà fini : rien à présenter
        deplacement["du"], deplacement["au"] = (du.isoformat() if du else ""), (au.isoformat() if au else "")
        # Là-bas aujourd'hui : un voyage, une rencontre ou une sortie hors de sa ville dont les dates couvrent
        # aujourd'hui. Peu importe la nature choisie par Gemini (un week-end à Belfort passait pour une « rencontre »).
        # Une sortie dans sa ville (un spectacle à L'Échandole, à Yverdon) n'est jamais un voyage : ni pause de
        # l'Actu locale, ni météo d'ailleurs. Gemini le dit (« dans_sa_ville »), et le lieu de l'agenda aussi.
        ville_habituelle = effectifs.get("ville_habituelle", "")
        chez_lui = element.get("dans_sa_ville") is True or lieu_dans_sa_ville(element, candidats + passes, ville_habituelle)
        deplacement["chez_lui"] = chez_lui
        deplacement["en_cours"] = bool(du and du <= aujourd_hui <= au and not chez_lui
                                       and est_ailleurs(deplacement["lieu"], ville_habituelle))
        deplacements.append(deplacement)
    deplacements.sort(key=lambda d: not d["en_cours"])     # le voyage en cours d'abord, gardé quoi qu'il arrive
    if deplacements:
        journal("Déplacements repérés : " + ", ".join(d["lieu"] + (" (en cours)" if d["en_cours"] else "") for d in deplacements))
    return deplacements[:int(effectifs.get("max_deplacements") or 2)]


# ───────────────────────────── écriture du script ───────────────────────────

def minutes_visees(effectifs: dict, collectes: dict | None = None) -> float:
    """Durée visée : celle choisie, plus un peu pour les approfondissements et les
    rubriques développées des règles (sinon elles mangent les actualités)."""
    developpees = sum(1 for c in (collectes or {}).values()
                      if (c.regle.get("rubrique") or {}).get("longueur") == "developpee")
    return effectifs["duree_minutes"] + (1 if effectifs.get("a_approfondir") else 0) + min(2.0, 0.5 * developpees)


def precisions_rubrique(cle_rubrique: str, effectifs: dict) -> str:
    """Ce que l'auditeur a réglé pour une rubrique fournie : ses thèmes (actualités globales et
    actu locale) et ses consignes, ajoutés à sa ligne du déroulé."""
    if cle_rubrique == "actualites":
        interets = [s for s in [str(effectifs.get("centres_interet") or "").strip()] if s]
        interets += effectifs.get("sujets_preferes") or []
        eviter = effectifs.get("sujets_a_eviter") or []
    elif cle_rubrique == "actu_locale":
        interets, eviter = effectifs.get("locale_preferes") or [], effectifs.get("locale_a_eviter") or []
    else:
        interets, eviter = [], []
    morceaux = []
    if interets:
        morceaux.append(f"Thèmes préférés de l'auditeur : {', '.join(interets)} ; donne-leur la priorité.")
    if eviter:
        morceaux.append(f"Thèmes qui ne l'intéressent pas : {', '.join(eviter)} ; ne les traite pas, même s'ils figurent dans les articles.")
    consignes = (effectifs.get("consignes_rubriques") or {}).get(cle_rubrique) or []
    if consignes:
        morceaux.append("Consignes de l'auditeur pour cette rubrique, à respecter : "
                        + " ; ".join(str(c).rstrip(" .") for c in consignes) + ".")
    return "".join(f" {m}" for m in morceaux)


def infos_locales(n: int) -> str:
    # « au plus » laissait Gemini s'arrêter à une seule : le nombre réglé est le nombre voulu.
    return "une seule information" if n <= 1 else f"{n} informations distinctes (moins seulement si les articles n'en offrent pas assez)"


def consigne_systeme(effectifs: dict, rubriques: list[tuple[str, str]] | None = None,
                     collectes: dict | None = None, modele: str | None = None) -> str:
    noms_animateurs = [x["nom"] for x in effectifs["animateurs"]]
    seul = len(noms_animateurs) == 1
    a, b = noms_animateurs[0], noms_animateurs[-1]
    collectes = collectes or {}
    minutes = minutes_visees(effectifs, collectes)
    # Chaque modèle écrit plus court (ou plus long) que demandé : on demande en proportion de ce que CE modèle
    # a réellement écrit les fois précédentes.
    mots = round(minutes * effectifs.get("mots_par_minute", VITESSES[effectifs["vitesse_parole"]][1])
                 / remplissage_du_modele(effectifs, modele))
    adresse = "Tutoie" if effectifs["tutoiement"] else "Vouvoie"
    prenom = effectifs.get("prenom_auditeur", "").strip()
    qui = f"{adresse} l'auditeur, qui s'appelle {prenom}." if prenom else f"{adresse} l'auditeur."
    # Thèmes et consignes propres à une rubrique : dans sa ligne du déroulé (precisions_rubrique).
    preferences = ""
    for consigne in effectifs.get("consignes") or []:
        preferences += f"\n- Consigne de style de l'auditeur, pour tout l'épisode, à respecter : {consigne}."
    ton = TONS.get(effectifs.get("ton", "naturel"), "")
    if ton:
        preferences += f"\n- {ton}"

    if rubriques is None:
        rubriques = list(moteur.RUBRIQUES.items())
    lignes = []
    for numero, (cle_rubrique, titre) in enumerate(rubriques, 1):
        if cle_rubrique in INSTRUCTIONS_RUBRIQUES:
            texte = INSTRUCTIONS_RUBRIQUES[cle_rubrique].format(
                n=effectifs["nombre_sujets"], ville=effectifs.get("ville_habituelle") or "la ville de l'auditeur",
                d_abord=pays_auditeur.profil()["d_abord"],
                infos_locales=infos_locales(int(effectifs.get("locale_sujets", 2)))) + precisions_rubrique(cle_rubrique, effectifs)
        else:
            regle = collectes[cle_rubrique].regle
            longueur = moteur.LONGUEURS.get((regle.get("rubrique") or {}).get("longueur"), "courte (2 à 4 répliques)")
            texte = (f"« {titre} » (rubrique {cle_rubrique}) : {regle.get('consigne', '')} Longueur : {longueur}. "
                     f"Appuie-toi sur la section RUBRIQUE {cle_rubrique}.")
        lignes.append(f"{numero}. {texte}")
    deroule = "\n".join(lignes)
    sans_rubrique = [(k, c) for k, c in collectes.items() if not c.regle.get("rubrique")]
    if sans_rubrique:
        deroule += ("\n\nRubriques particulières du jour, à intégrer là où c'est le plus naturel (voir les sections RUBRIQUE) :\n"
                    + "\n".join(f"- {k} : {c.regle.get('consigne', '')}" for k, c in sans_rubrique))
    cles = [c for c, _ in rubriques]
    return f"""Tu écris le script d'un podcast audio quotidien, personnel et privé, écouté par une seule personne au réveil.
{f"Il est présenté par une seule voix, {a}, qui s'adresse directement à l'auditeur comme une chronique de radio matinale : vivante, chaleureuse, avec une pointe d'humour, mais toujours claire, précise et utile. Toutes les répliques sont dites par {a}." if seul else f"Il est animé par deux voix, {a} et {b}, qui discutent ensemble à la manière des « Audio Overviews » de NotebookLM : une vraie conversation, vivante et chaleureuse, avec des relances, des réactions spontanées et une pointe d'humour, mais toujours claire, précise et utile."}

Écris le script complet de l'épisode du jour, réplique par réplique, à partir UNIQUEMENT des informations fournies.

Déroulé (dans cet ordre) :
{deroule}

Style et règles :
- Français parlé naturel, ton de radio matinale, phrases courtes faciles à suivre à l'oral.
- {qui}
- {"L'animateur ne raconte pas d'anecdotes personnelles inventées." if seul else "Les deux animateurs apportent du contenu : pas de « oui », « exactement » ou « tout à fait » en boucle. Ils ne racontent pas d'anecdotes personnelles inventées."}
- Quelques hésitations ou interjections naturelles sont bienvenues (« bon », « alors », « ah oui »), sans excès.
- N'invente AUCUN fait, chiffre, citation, nom ou détail d'actualité absent des informations fournies. Si un titre est ambigu, reste général. Ne présente jamais une supposition comme un fait. Tu ne connais ni la météo du jour ni l'humeur de l'auditeur : n'en parle que si les informations fournies le permettent.
- Sur les sujets politiques ou de société, reste neutre et factuel, sans donner d'opinion.
- Si la section ÉPISODE PRÉCÉDENT est fournie, ne répète pas ce qui a déjà été dit : pour un sujet qui continue, dis ce qui est nouveau.
- Ne lis à voix haute ni adresse web, ni numéro de téléphone, ni code, ni numéro d'article entre crochets.
- Pas de markdown, pas d'emoji, pas de didascalies entre parenthèses ou crochets : chaque réplique est lue telle quelle.
- Écris les heures comme on les dit (« 9 h 30 », « midi », « 14 h ») et les nombres de façon naturelle.
- Avec parcimonie ({MAX_BALISES} fois au maximum sur tout l'épisode), tu peux insérer ces sons non verbaux, écrits en anglais entre chevrons : <laugh>, <chuckle>, <sigh>, <breath>, <short pause>.
- {"Pas de réaction entre barres verticales : il n'y a qu'une voix." if seul else f"{MAX_REACTIONS - 1} fois au maximum, tu peux glisser une très courte réaction de l'autre animateur entre barres verticales au milieu d'une réplique, par exemple : « Et le budget a été adopté hier soir |ah enfin| après trois jours de débat. »"}
- Longueur : entre {mots} et {round(mots * 1.1)} mots au total, pour durer {minutes:g} minutes à l'oral, en {round(minutes * 6)} à {round(minutes * 10)} répliques. C'est important : n'écris pas moins de {mots} mots ; développe plutôt les sujets. La clôture reste courte quoi qu'il arrive : ne rallonge jamais les au revoir pour atteindre la longueur.{preferences}

Remplis aussi « titre » (court, accrocheur, sans date), « sujets » (les sujets d'actualité traités, dans l'ordre, en quelques mots chacun), « sources » (les numéros des articles dont l'épisode parle) et, pour chaque réplique, « rubrique » : la clé de la rubrique du déroulé à laquelle elle appartient, parmi {", ".join(cles)}. Quand une rubrique enchaîne plusieurs sujets (plusieurs actualités, par exemple), donne aussi à chacune de ses répliques un « sujet » de deux à cinq mots (ex. « Budget vaudois adopté »), le même tant qu'on parle de ce sujet : l'auditeur s'en sert comme chapitres pour passer un sujet. Un sujet après l'autre, sans revenir en arrière. Laisse « sujet » vide dans une rubrique d'un seul sujet."""


def demande_du_jour(reglages: dict, maintenant: dt.datetime, agenda: str,
                    sections: list[tuple[str, str]], remarques: list[str]) -> str:
    blocs = [f"Nous sommes le {date_longue(maintenant.date())}, il est {heure_parlee(maintenant)} "
             f"(fuseau {reglages['fuseau_horaire']}).", f"=== AGENDA ===\n{agenda}"]
    blocs += [f"=== {titre} ===\n{contenu}" for titre, contenu in sections if contenu]
    if remarques:
        blocs.append("À signaler en une phrase pendant l'épisode : " + "; ".join(remarques) + ".")
    blocs.append("Écris le script de l'épisode d'aujourd'hui.")
    return "\n\n".join(blocs)


def schema_script(noms: list[str], rubriques: list[str] | None = None) -> dict:
    proprietes: dict[str, Any] = {
        "animateur": {"type": "string", "enum": noms},
        "texte": {"type": "string", "description": "Ce que dit l'animateur, lu tel quel."},
    }
    requis = ["animateur", "texte"]
    if rubriques:
        proprietes["rubrique"] = {"type": "string", "enum": rubriques,
                                  "description": "Rubrique du déroulé à laquelle appartient la réplique."}
        proprietes["sujet"] = {"type": "string",
                               "description": "Dans une rubrique qui traite plusieurs sujets (actualités, actu locale…) : "
                                              "le sujet dont parle la réplique, en deux à cinq mots, identique pour toutes "
                                              "les répliques de ce sujet ; toujours rempli dans les actualités, "
                                              "l'actu locale et À creuser. Vide pour une rubrique d'un seul sujet."}
        requis += ["rubrique", "sujet"]
    return {
        "type": "object",
        "properties": {
            "titre": {"type": "string", "description": "Titre court de l'épisode, sans date."},
            "repliques": {
                "type": "array",
                "minItems": 6,
                "items": {"type": "object", "properties": proprietes, "required": requis},
            },
            "sujets": {"type": "array", "items": {"type": "string"},
                       "description": "Sujets abordés, dans l'ordre, en quelques mots chacun."},
            "sources": {"type": "array", "items": {"type": "integer"},
                        "description": "Numéros des articles utilisés."},
            **({"idees": {"type": "array", "items": {"type": "string"},
                          "description": "Idées de visites ou d'activités proposées dans la rubrique déplacements, "
                                         "en quelques mots chacune (ex. « musée Réattu à Arles »)."}}
               if rubriques and "deplacements" in rubriques else {}),
        },
        "required": ["titre", "repliques", "sujets", "sources"]
                    + (["idees"] if rubriques and "deplacements" in rubriques else []),
    }


def nettoyer_replique(texte: str, compteurs: dict[str, int]) -> str:
    """Rend une réplique sûre pour la synthèse vocale (lue mot pour mot)."""
    texte = texte.replace("\x00", " ")
    texte = re.sub(r"\[[^\]]*\]", " ", texte)            # références [3], didascalies
    texte = re.sub(r"[*_#`~]+", "", texte)                 # restes de markdown
    texte = re.sub(r"https?://\S+", "", texte)
    gardes: list[str] = []

    def garder(fragment: str) -> str:
        gardes.append(fragment)
        return f" \x00{len(gardes) - 1}\x00 "

    def balise(correspondance: re.Match) -> str:
        nom = correspondance.group(1).strip().lower()
        if nom in BALISES_AUTORISEES and compteurs["balises"] < MAX_BALISES:
            compteurs["balises"] += 1
            return garder(f"<{nom}>")
        return " "

    def reaction(correspondance: re.Match) -> str:
        contenu = correspondance.group(1).strip()
        if len(contenu.split()) > 5:        # pas une réaction : on garde les mots
            return f" {contenu} "
        if contenu and compteurs["reactions"] < MAX_REACTIONS:
            compteurs["reactions"] += 1
            return garder(f"|{contenu}|")
        return " "

    texte = re.sub(r"<([^<>]{1,30})>", balise, texte)
    texte = re.sub(r"\|([^|\x00]*)\|", reaction, texte)
    texte = re.sub(r"[<>|]", " ", texte)                   # restes orphelins
    texte = "".join(c for c in texte if unicodedata.category(c) not in ("So", "Cs", "Co"))
    texte = re.sub(r"\x00(\d+)\x00", lambda m: gardes[int(m.group(1))], texte)
    texte = re.sub(r"\s+", " ", texte).strip()
    return re.sub(r"\s+([.,])", r"\1", texte)


# La clôture : un rappel et le mot de la fin. Un modèle (léger surtout) qui manque de matière
# pour atteindre la longueur demandée rallonge parfois les au revoir pendant des minutes.
CLOTURE_REPLIQUES = 4      # au plus : les 3 premières et la dernière
CLOTURE_MOTS = 140         # au plus sur toute la clôture
CLOTURE_MOTS_REPLIQUE = 60  # une réplique de clôture plus longue est coupée (début et dernière phrase)


def phrases(texte: str) -> list[str]:
    return [p for p in re.split(r"(?<=[.!?…])\s+", texte.strip()) if p]


def raccourcir_replique_cloture(texte: str) -> str:
    if len(texte.split()) <= CLOTURE_MOTS_REPLIQUE:
        return texte
    liste = phrases(texte)
    if len(liste) < 2:
        return texte
    gardees, mots = [], len(liste[-1].split())
    for phrase in liste[:-1]:
        if gardees and mots + len(phrase.split()) > CLOTURE_MOTS_REPLIQUE:
            break
        gardees.append(phrase)
        mots += len(phrase.split())
    return " ".join(gardees + [liste[-1]])


def raccourcir_cloture(repliques: list[dict]) -> list[dict]:
    """Garde une clôture courte : seules les dernières répliques d'affilée marquées « cloture » sont
    touchées (les 3 premières et la toute dernière, au plus CLOTURE_MOTS mots)."""
    debut = len(repliques)
    while debut > 0 and repliques[debut - 1].get("rubrique") == "cloture":
        debut -= 1
    fin = repliques[debut:]
    if not fin:
        return repliques
    avant = sum(len(r["texte"].split()) for r in fin)
    fin = [{**r, "texte": raccourcir_replique_cloture(r["texte"])} for r in fin]
    if len(fin) > CLOTURE_REPLIQUES:
        fin = fin[:CLOTURE_REPLIQUES - 1] + fin[-1:]
    while len(fin) > 2 and sum(len(r["texte"].split()) for r in fin) > CLOTURE_MOTS:
        del fin[-2]                       # on retire par la fin, en gardant le dernier mot
    apres = sum(len(r["texte"].split()) for r in fin)
    if apres < avant:
        journal(f"Clôture trop longue ({avant} mots) : ramenée à {apres} mots.")
    return repliques[:debut] + fin


def nettoyer_script(script: dict, noms: list[str], rubriques: list[str] | None = None) -> dict:
    compteurs = {"balises": 0, "reactions": 0}
    par_nom = {sans_accents(n).lower(): n for n in noms}
    repliques: list[dict] = []
    for brute in script.get("repliques") or []:
        if not isinstance(brute, dict):
            continue
        texte = nettoyer_replique(str(brute.get("texte", "")), compteurs)
        if not re.search(r"\w", texte.replace("|", "")):
            continue
        nom = par_nom.get(sans_accents(str(brute.get("animateur", ""))).lower().strip())
        if nom is None:   # nom inconnu : on alterne
            nom = noms[1] if len(noms) > 1 and repliques and repliques[-1]["animateur"] == noms[0] else noms[0]
        rubrique = str(brute.get("rubrique", ""))
        if rubriques is not None:
            if rubrique not in rubriques:
                rubrique = repliques[-1]["rubrique"] if repliques else rubriques[0] if rubriques else ""
        sujet = tronquer(re.sub(r"\s+", " ", str(brute.get("sujet") or "")).strip(" .«»\"'"), 50) if rubriques is not None else ""
        if (repliques and repliques[-1]["animateur"] == nom and repliques[-1].get("rubrique", "") == rubrique
                and repliques[-1].get("sujet", "") == sujet):
            repliques[-1]["texte"] += " " + texte          # deux répliques d'affilée
        else:
            replique = {"animateur": nom, "texte": texte}
            if rubriques is not None:
                replique["rubrique"] = rubrique
                if sujet:
                    replique["sujet"] = sujet
            repliques.append(replique)
    if rubriques is not None and "cloture" in rubriques:
        repliques = raccourcir_cloture(repliques)
    if len(repliques) < 4:
        raise ErreurPodcast("Le script renvoyé par Gemini est trop court ou vide.")
    sources = sorted({int(s) for s in script.get("sources") or []
                      if isinstance(s, (int, float, str)) and str(s).strip().isdigit()})
    titre = nettoyer_replique(str(script.get("titre", "")), {"balises": 99, "reactions": 99})
    return {"titre": tronquer(titre.replace("|", ""), 60) or "Le point du matin",
            "repliques": repliques, "sources": sources,
            "sujets": nettoyer_liste(script.get("sujets"), 12),
            "idees": nettoyer_liste(script.get("idees"), 8)}


script_mots_vises = [0]   # mots visés pour l'épisode en cours (mesure du remplissage, après l'épisode)
script_modele = [""]      # modèle qui a écrit le script de l'épisode en cours (le remplissage se mesure par modèle)


def ecrire_script(effectifs: dict, cle: str, maintenant: dt.datetime, agenda: str,
                  sections: list[tuple[str, str]], remarques: list[str],
                  rubriques: list[tuple[str, str]] | None = None, collectes: dict | None = None) -> dict:
    noms = [a["nom"] for a in effectifs["animateurs"]]
    cles = [c for c, _ in rubriques] if rubriques else None

    def adapter(modele: str, corps: dict) -> dict:     # la longueur demandée dépend du modèle qui écrit
        return {**corps, "system_instruction": consigne_systeme(effectifs, rubriques, collectes, modele)}

    systeme = consigne_systeme(effectifs, rubriques, collectes)
    # Les modèles principaux d'abord, qu'on retente s'ils sont surchargés ; les légers en dernier recours.
    brut, modele = demander_json_par_niveaux(
        systeme, demande_du_jour(effectifs, maintenant, agenda, sections, remarques),
        schema_script(noms, cles), effectifs["modeles_texte"], effectifs["modeles_rapides"], cle,
        reflexion=effectifs["reflexion"], tours=TOURS_EPISODE, adapter=adapter)
    script = nettoyer_script(brut, noms, cles)
    mots = sum(len(r["texte"].split()) for r in script["repliques"])
    minutes = minutes_visees(effectifs, collectes)
    vise = round(minutes * effectifs.get("mots_par_minute", 180))
    script_mots_vises[0] = vise
    script_modele[0] = modele
    if mots < SEUIL_SCRIPT_COURT * vise:     # script trop court (fréquent avec les modèles légers) : on le fait étoffer
        journal(f"Script trop court ({mots} mots pour {vise} visés) : demande d'une version plus longue.")
        try:
            plus_long, _ = demander_json(
                systeme,
                demande_du_jour(effectifs, maintenant, agenda, sections, remarques)
                + f"\n\nUne première version ne faisait que {mots} mots : c'est trop court. "
                  f"Écris une version complète d'au moins {vise} mots, en développant chaque sujet.",
                schema_script(noms, cles), [modele], cle, reflexion=effectifs["reflexion"], tours=1, adapter=adapter)
            candidat = nettoyer_script(plus_long, noms, cles)
            mots_candidat = sum(len(r["texte"].split()) for r in candidat["repliques"])
            if mots_candidat > mots:
                script, mots = candidat, mots_candidat
        except ErreurPodcast as erreur:
            journal(f"Version plus longue impossible ({erreur}) : on garde la première.")
    journal(f"Script écrit par {modele} : « {script['titre']} », "
            f"{len(script['repliques'])} répliques, {mots} mots.")
    return script


# ───────────────────────────────── voix ─────────────────────────────────────

def decouper(repliques: list[tuple[str, str]], maximum: int) -> list[list[tuple[str, str]]]:
    morceaux: list[list[tuple[str, str]]] = [[]]
    taille = 0
    for replique in repliques:
        if morceaux[-1] and taille + len(replique[1]) > maximum:
            morceaux.append([])
            taille = 0
        morceaux[-1].append(replique)
        taille += len(replique[1])
    return morceaux


def variantes_voix(morceau: list[tuple[str, str]], voix: dict[str, str],
                   style: str = "") -> list[dict]:
    """Requête Gemini TTS multi-locuteurs (format 3.8), puis versions simplifiées.
    Le style (vitesse de parole) est retiré en dernier recours si l'API le refuse."""
    locuteurs = [{"speaker": locuteur, "voice": nom_voix} for locuteur, nom_voix in voix.items()]

    def entree(avec_style: bool) -> list[dict]:
        def annotation(locuteur: str) -> dict[str, str]:
            meta = {"type": "speech_metadata", "speaker": locuteur}
            if avec_style and style:
                meta["style"] = style
            return meta
        return [{
            "type": "user_input",
            "content": [{"type": "text", "text": texte, "annotations": [annotation(locuteur)]}
                        for locuteur, texte in morceau],
        }]
    pcm = {"type": "audio", "mime_type": "audio/l16", "sample_rate": TAUX_PAR_DEFAUT}
    variantes = []
    for avec_style in ([True, False] if style else [False]):
        variantes += [
            {"input": entree(avec_style), "response_format": pcm, "store": False,
             "generation_config": {"speech_config": {"mode": "conversational",
                                                     "speakers": locuteurs}}},
            {"input": entree(avec_style), "response_format": pcm, "store": False,
             "generation_config": {"speech_config": {"speakers": locuteurs}}},
            {"input": entree(avec_style), "response_format": {"type": "audio"}, "store": False,
             "generation_config": {"speech_config": {"speakers": locuteurs}}},
        ]
    return variantes


def pcm_depuis_wav(donnees: bytes) -> tuple[bytes, int]:
    """Extrait le PCM 16 bits d'un fichier WAV (lecture manuelle, tolérante)."""
    position, taux, canaux, bits, pcm = 12, TAUX_PAR_DEFAUT, 1, 16, None
    while position + 8 <= len(donnees):
        identifiant_bloc = donnees[position:position + 4]
        taille = struct.unpack("<I", donnees[position + 4:position + 8])[0]
        debut = position + 8
        if identifiant_bloc == b"fmt ":
            _, canaux, taux = struct.unpack("<HHI", donnees[debut:debut + 8])
            bits = struct.unpack("<H", donnees[debut + 14:debut + 16])[0]
        elif identifiant_bloc == b"data":
            fin = len(donnees) if taille in (0, 0xFFFFFFFF) else min(len(donnees), debut + taille)
            pcm = donnees[debut:fin]
            break
        position = debut + taille + (taille % 2)
    if pcm is None or bits != 16:
        raise ErreurPodcast("Audio WAV inattendu renvoyé par Gemini.")
    if canaux == 2:                       # stéréo → mono (canal gauche)
        pcm = b"".join(pcm[i:i + 2] for i in range(0, len(pcm) - 3, 4))
    return pcm, taux


def extraire_audio(reponse: dict) -> tuple[bytes, int]:
    blocs = [c for c in contenus_produits(reponse) if c.get("type") == "audio" and c.get("data")]
    if not blocs:
        raise ErreurPodcast("Gemini n'a renvoyé aucun audio.")
    morceaux: list[bytes] = []
    taux = None
    for bloc in blocs:
        donnees = base64.b64decode(bloc["data"])
        if donnees[:4] == b"RIFF" or str(bloc.get("mime_type", "")).startswith("audio/wav"):
            pcm, taux_bloc = pcm_depuis_wav(donnees)
        else:
            pcm, taux_bloc = donnees, int(bloc.get("sample_rate") or TAUX_PAR_DEFAUT)
        taux = taux or taux_bloc
        morceaux.append(pcm)
    if len(morceaux) > 1:
        plus_long = max(morceaux, key=len)
        if len(plus_long) >= 0.9 * sum(len(m) for m in morceaux):
            morceaux = [plus_long]           # blocs cumulatifs : on garde le complet
    pcm = b"".join(morceaux)
    return pcm[: len(pcm) - (len(pcm) % 2)], taux or TAUX_PAR_DEFAUT


def silence(secondes: float, taux: int) -> bytes:
    return b"\x00\x00" * int(secondes * taux)


def synthetiser_morceau(morceau: list[tuple[str, str]], voix: dict[str, str], cle: str,
                        etat: dict, profondeur: int = 0) -> tuple[bytes, int]:
    reponse, modele = appeler_avec_variantes(
        variantes_voix(morceau, voix, etat.get("style", "")), etat["modeles"], cle, 300, etat)
    pcm, taux = extraire_audio(reponse)
    duree = len(pcm) / (2 * taux)
    attendue = sum(len(t) for _, t in morceau) / CARACTERES_PAR_SECONDE
    journal(f"Voix ({modele}) : {duree:.0f} s d'audio pour ~{attendue:.0f} s attendues.")
    tronque = reponse.get("status") == "incomplete" or duree < 0.45 * attendue
    if tronque and len(morceau) > 1 and profondeur < 3:
        journal("Audio incomplet : on recommence en deux moitiés.")
        moitie = len(morceau) // 2
        debut, taux_a = synthetiser_morceau(morceau[:moitie], voix, cle, etat, profondeur + 1)
        fin, _ = synthetiser_morceau(morceau[moitie:], voix, cle, etat, profondeur + 1)
        return debut + silence(0.3, taux_a) + fin, taux_a
    return pcm, taux


def synthetiser(script: dict, effectifs: dict, cle: str,
                minutage: list[float] | None = None) -> tuple[bytes, int]:
    """Met le script en voix. Si « minutage » est fourni, il reçoit l'instant de
    début (en secondes, dans le MP3 final) de chaque réplique : pour les chapitres."""
    ids = {a["nom"]: identifiant(a["nom"]) for a in effectifs["animateurs"]}
    voix = {ids[a["nom"]]: a["voix"] for a in effectifs["animateurs"]}
    if len(voix) == 1:
        # Une seule voix : la requête multi-locuteurs garde un second locuteur, muet, de même voix.
        voix["Second"] = next(iter(voix.values()))
    repliques = [(ids[r["animateur"]], r["texte"]) for r in script["repliques"]]
    morceaux = decouper(repliques, int(effectifs["caracteres_par_requete_voix"]))
    etat: dict[str, Any] = {"variante": 0, "modeles": list(effectifs["modeles_voix"]),
                            "style": VITESSES[effectifs["vitesse_parole"]][0]}
    sons: list[bytes] = []
    taux = None
    instant = 0.3                      # silence d'ouverture ajouté par encoder_mp3
    for numero, morceau in enumerate(morceaux, 1):
        journal(f"Mise en voix {numero}/{len(morceaux)} "
                f"({sum(len(t) for _, t in morceau)} caractères)…")
        pcm, taux_morceau = synthetiser_morceau(morceau, voix, cle, etat)
        if taux and taux_morceau != taux:
            raise ErreurPodcast("Fréquences audio incohérentes entre les morceaux.")
        taux = taux_morceau
        sons.append(pcm)
        if minutage is not None:
            if numero > 1:
                instant += 0.4
            duree = len(pcm) / (2 * taux)
            total = sum(len(t) for _, t in morceau) or 1
            for _, texte in morceau:
                minutage.append(round(instant, 1))
                instant += duree * len(texte) / total
    taux = taux or TAUX_PAR_DEFAUT
    return silence(0.4, taux).join(sons), taux


def calculer_chapitres(script: dict, minutage: list[float],
                       rubriques: list[tuple[str, str]] | None) -> list[tuple]:
    """Début de chaque rubrique dans l'épisode : [(secondes, titre)] ; dans une rubrique qui traite
    plusieurs sujets (champ « sujet » des répliques), chacun en plus : (secondes, sujet, 1), juste après
    sa rubrique. Une rubrique d'un seul sujet n'a pas de sous-chapitre."""
    if not rubriques or len(minutage) != len(script["repliques"]):
        return []
    titres = dict(rubriques)
    blocs: list[list] = []                 # [rubrique (instant, titre), [(instant, sujet), …]]
    precedente = None
    for replique, instant in zip(script["repliques"], minutage):
        rubrique = replique.get("rubrique")
        if rubrique and rubrique != precedente and rubrique in titres:
            blocs.append([(0.0 if not blocs else instant, titres[rubrique]), []])
            precedente = rubrique
        sujet = str(replique.get("sujet") or "").strip()
        if blocs and sujet and rubrique == precedente:
            sujets = blocs[-1][1]
            if not sujets or sans_accents(sujets[-1][1]).lower() != sans_accents(sujet).lower():
                sujets.append((max(instant, blocs[-1][0][0]), sujet))
    chapitres: list[tuple] = []
    for debut, sujets in blocs:
        chapitres.append(debut)
        if len({sans_accents(t).lower() for _, t in sujets}) >= 2:
            chapitres.extend((t, titre, 1) for t, titre in sujets)
    return chapitres


def chapitres_a_plat(chapitres: list[tuple]) -> list[tuple[float, str]]:
    """Chapitres d'une seule liste, pour le MP3 et les applis de podcasts : un sujet s'appelle
    « Rubrique · sujet », et une rubrique dont le premier sujet commence avec elle disparaît derrière lui."""
    plats: list[tuple[float, str]] = []
    rubrique = ""
    for i, (t, titre, *niveau) in enumerate(chapitres):
        if niveau and niveau[0]:
            plats.append((t, f"{rubrique} · {titre}" if rubrique else titre))
            continue
        rubrique = titre
        suivant = chapitres[i + 1] if i + 1 < len(chapitres) else None
        if suivant and len(suivant) > 2 and suivant[2] and suivant[0] - t < 1:
            continue
        plats.append((t, titre))
    return plats


def minute_seconde(secondes: float) -> str:
    secondes = int(round(secondes))
    return f"{secondes // 60}:{secondes % 60:02d}"


def encoder_mp3(pcm: bytes, taux: int, debit_kbps: int) -> bytes:
    pcm = silence(0.3, taux) + pcm + silence(0.8, taux)
    encodeur = lameenc.Encoder()
    encodeur.set_bit_rate(debit_kbps)
    encodeur.set_in_sample_rate(taux)
    encodeur.set_channels(1)
    encodeur.set_quality(2)
    return bytes(encodeur.encode(pcm) + encodeur.flush())


def _cadre_id3(nom: str, donnees: bytes) -> bytes:
    return nom.encode("ascii") + len(donnees).to_bytes(4, "big") + b"\x00\x00" + donnees


def _texte_id3(texte: str) -> bytes:
    return b"\x01" + str(texte).encode("utf-16") + b"\x00\x00"     # UTF-16 avec BOM


def etiquette_chapitres(chapitres: list[tuple[float, str]], duree_s: float, titre: str = "") -> bytes:
    """Étiquette ID3v2.3 à mettre devant le MP3 : le titre et un chapitre (CHAP) par rubrique,
    reliés par une table (CTOC). Les applis de podcasts (Apple Podcasts, AntennaPod, Pocket Casts…)
    montrent alors les rubriques et permettent de passer de l'une à l'autre. Vide sans chapitres."""
    cadres = [_cadre_id3("TIT2", _texte_id3(titre))] if titre else []
    utiles = [(max(0.0, float(t)), str(nom)) for t, nom in chapitres or [] if str(nom).strip()]
    if len(utiles) >= 2:
        fin_ms = int(max(duree_s, utiles[-1][0] + 1) * 1000)
        ids = [f"ch{i}".encode("ascii") for i in range(len(utiles))]
        cadres.append(_cadre_id3("CTOC", b"toc\x00" + b"\x03" + bytes([len(ids)]) + b"".join(i + b"\x00" for i in ids)))
        for i, (debut, nom) in enumerate(utiles):
            fin = int(utiles[i + 1][0] * 1000) if i + 1 < len(utiles) else fin_ms
            corps = (ids[i] + b"\x00" + int(debut * 1000).to_bytes(4, "big") + max(fin, int(debut * 1000)).to_bytes(4, "big")
                     + b"\xff\xff\xff\xff" * 2 + _cadre_id3("TIT2", _texte_id3(nom)))
            cadres.append(_cadre_id3("CHAP", corps))
    if not cadres:
        return b""
    contenu = b"".join(cadres)
    taille = len(contenu)
    synchro = bytes([(taille >> 21) & 0x7F, (taille >> 14) & 0x7F, (taille >> 7) & 0x7F, taille & 0x7F])
    return b"ID3\x03\x00\x00" + synchro + contenu


def rubriques_pour_bot(script: dict, rubriques: list[tuple[str, str]] | None,
                       sources: list[tuple[str, str, str]]) -> dict[str, dict]:
    """Ce que chaque rubrique a dit dans l'épisode (texte) et les liens qu'elle a cités : le bot les garde
    pour le résumé de la rubrique dans l'application. {identifiant: {titre, texte, sources}}."""
    titres = dict(rubriques or [])
    morceaux: dict[str, list[str]] = {}
    for r in script["repliques"]:
        cle_rubrique = r.get("rubrique")
        if cle_rubrique in titres:
            morceaux.setdefault(cle_rubrique, []).append(f"{r['animateur']} : {r['texte']}")
    resultat = {}
    for cle_rubrique, lignes in morceaux.items():
        titre = titres[cle_rubrique]
        resultat[cle_rubrique] = {
            "titre": titre, "texte": "\n".join(lignes)[:4000],
            "sources": [{"titre": t, "url": u} for s, t, u in sources if s == titre][:10]}
    return resultat


# Mots trop communs pour reconnaître une sortie dans le texte de l'épisode.
MOTS_SANS_PREUVE = {"agenda", "sorties", "sortie", "culturelles", "culturel", "evenements", "evenement", "programme",
                    "janvier", "fevrier", "mars", "avril", "juin", "juillet", "aout", "septembre", "octobre",
                    "novembre", "decembre", "samedi", "dimanche", "lundi", "mardi", "mercredi", "jeudi", "vendredi",
                    "concert", "concerts", "exposition", "spectacle", "festival", "marche", "theatre", "officiel",
                    "office", "tourisme", "accueil", "pays", "ville", "commune", "region"}


def sortie_racontee(article: Article, texte: str) -> bool:
    """Une sortie du moment dont l'épisode parle sans avoir cité son numéro : deux mots distinctifs de
    son titre (un seul s'il n'en a qu'un) se retrouvent dans le texte."""
    decouper = lambda t: set(re.findall(r"[a-z0-9]+", sans_accents(str(t).lower())))
    mots = {m for m in decouper(article.titre) if len(m) >= 5 and m not in MOTS_SANS_PREUVE and not m.isdigit()}
    mots -= decouper(article.section or "")          # le lieu lui-même ne prouve rien
    if not mots:
        return False
    dits = decouper(texte)
    return len(mots & dits) >= min(2, len(mots))


def sources_episode(script: dict, articles: list[Article], collectes: dict | None) -> list[tuple[str, str, str]]:
    """Articles cités et liens des recherches, sans doublon : (section, titre, adresse). Les sorties
    du moment d'un déplacement dont l'épisode parle y sont aussi, même sans numéro cité."""
    numeros = set(script["sources"])
    texte = " ".join(str(r.get("texte", "")) for r in script.get("repliques") or [])
    liens = [(a.section or moteur.RUBRIQUES["actualites"], a.titre, a.lien) for a in articles if a.lien and (
        a.numero in numeros or (a.etiquette == ETIQUETTE_SORTIES and sortie_racontee(a, texte)))]
    for collecte in (collectes or {}).values():
        regle = collecte.regle or {}
        section = ((regle.get("rubrique") or {}).get("titre") or regle.get("titre") or "Rubrique")
        liens += [(section, titre, url) for titre, url in (collecte.liens or []) if url]
    vus: set[str] = set()
    return [(s, t, u) for s, t, u in liens if not (u in vus or vus.add(u))]


# ───────────────────────────────── principal ────────────────────────────────

def separer_urls(valeur: str) -> list[str]:
    return [u for u in re.split(r"[\s,;]+", valeur or "") if u.startswith(("http", "webcal"))]


@dataclass
class Contenu:
    agenda: str
    sections: list[tuple[str, str]]
    proches: list[Evenement]            # événements des jours_agenda prochains jours
    prochain: Evenement | None          # prochain événement, si l'agenda proche est vide
    articles: list[Article]
    remarques: list[str]
    deplacements: list[dict]
    collectes: dict = None              # règles appliquées : identifiant → moteur.Collecte
    rubriques: list = None              # déroulé du jour : [(clé, titre)]
    titres_regles: list = None          # titres des actus données aux rubriques personnalisées (mémoire)


JOURS_MEMOIRE_ARTICLES = 7


def articles_deja_traites(memoire: dict, maintenant: dt.datetime) -> set[str]:
    """Titres (normalisés) des articles déjà racontés ces derniers jours, hors aujourd'hui."""
    limite = (maintenant.date() - dt.timedelta(days=JOURS_MEMOIRE_ARTICLES)).isoformat()
    aujourd_hui = maintenant.date().isoformat()
    return {k for k, jour in (memoire.get("articles_vus") or {}).items()
            if isinstance(jour, str) and limite <= jour < aujourd_hui}


def retenir_articles(memoire: dict, articles: list, citees: set[int], maintenant: dt.datetime,
                     autres: list[str] | None = None) -> None:
    """Note les articles cités (à défaut, les premiers de la liste), et les actus des
    rubriques personnalisées (« autres », titres), pour ne pas les répéter demain."""
    jour = maintenant.date().isoformat()
    limite = (maintenant.date() - dt.timedelta(days=JOURS_MEMOIRE_ARTICLES + 3)).isoformat()
    vus = {k: j for k, j in (memoire.get("articles_vus") or {}).items() if isinstance(j, str) and j >= limite}
    choisis = [a for a in articles if a.numero in citees]
    if len(choisis) < 6:
        choisis += [a for a in articles if a not in choisis][: 8 - len(choisis)]
    for k in [cle_titre(a.titre) for a in choisis] + [cle_titre(t) for t in autres or []]:
        if k:
            vus[k] = jour
    memoire["articles_vus"] = dict(sorted(vus.items(), key=lambda x: x[1])[-400:])


JOURS_MEMOIRE_LIEUX = 30


def lieu_deja_presente(memoire: dict, deplacement: dict, maintenant: dt.datetime) -> dict | None:
    """Ce qui a déjà été dit d'un lieu de déplacement ces dernières semaines (avant aujourd'hui)."""
    aujourd_hui = maintenant.date().isoformat()
    for entree in memoire.get("lieux_presentes") or []:
        if not isinstance(entree, dict):
            continue
        dates = [d for d in entree.get("dates") or [] if isinstance(d, str) and d < aujourd_hui]
        if dates and (meme_lieu(entree.get("lieu", ""), deplacement["lieu"])
                      or (entree.get("evenement") and cle_titre(entree["evenement"]) == cle_titre(deplacement.get("evenement", "")))):
            return {**entree, "dates": dates}
    return None


def retenir_lieux(memoire: dict, deplacements: list[dict], idees: list[str], maintenant: dt.datetime) -> None:
    """Note les lieux présentés aujourd'hui et les idées proposées, pour la suite du compte à rebours."""
    jour = maintenant.date()
    limite = (jour - dt.timedelta(days=JOURS_MEMOIRE_LIEUX)).isoformat()
    lieux = [e for e in memoire.get("lieux_presentes") or []
             if isinstance(e, dict) and max(e.get("dates") or [""]) >= limite]
    idees = nettoyer_liste(idees, 8, 80)
    for deplacement in deplacements:
        entree = next((e for e in lieux if meme_lieu(e.get("lieu", ""), deplacement["lieu"])
                       or (e.get("evenement") and cle_titre(e["evenement"]) == cle_titre(deplacement.get("evenement", "")))), None)
        if entree is None:
            entree = {"lieu": deplacement["lieu"], "evenement": deplacement.get("evenement", ""), "dates": [], "idees": []}
            lieux.append(entree)
        entree["dates"] = sorted(set(entree.get("dates") or []) | {jour.isoformat()})[-15:]
        entree["idees"] = nettoyer_liste((entree.get("idees") or []) + idees, 100, 80)[-20:]
    memoire["lieux_presentes"] = lieux[-10:]


def deja_presente_en_mots(deja: dict, maintenant: dt.datetime) -> str:
    derniere = dt.date.fromisoformat(max(deja["dates"]))
    ecart = (maintenant.date() - derniere).days
    quand = "hier" if ecart == 1 else f"il y a {ecart} jours"
    fois = len(deja["dates"])
    texte = f"  Déjà présenté dans {fois} épisode{'s' if fois > 1 else ''} (dernière fois {quand})."
    if deja.get("idees"):
        texte += " Idées déjà proposées : " + " ; ".join(deja["idees"]) + "."
    return texte + (" Fais court : un rappel de la date, puis une seule idée nouvelle (absente de cette liste) "
                    "et seulement les actus nouvelles ci-dessous.")


def resumer_episode_precedent(memoire: dict, maintenant: dt.datetime) -> str:
    episode = memoire.get("dernier_episode") or {}
    try:
        jour = dt.date.fromisoformat(str(episode.get("date", "")))
    except ValueError:
        return ""
    ecart = (maintenant.date() - jour).days
    if not 1 <= ecart <= 3:
        return ""
    quand = "hier" if ecart == 1 else f"il y a {ecart} jours"
    lignes = [f"Épisode d'{quand} : « {episode.get('titre', '')} »."]
    if episode.get("sujets"):
        lignes.append("Sujets abordés : " + "; ".join(map(str, episode["sujets"])) + ".")
    if episode.get("deplacements"):
        lignes.append("Lieux déjà présentés : " + ", ".join(map(str, episode["deplacements"])) + ".")
    return "\n".join(lignes)


def heure_lisible(heure: str) -> str:
    """« 06:45 » → « 6 h 45 »."""
    try:
        heures, minutes = (int(x) for x in heure.replace("h", ":").split(":")[:2])
    except ValueError:
        return heure
    return heure_parlee(dt.datetime(2000, 1, 1, heures % 24, minutes % 60))


def raison_lisible(message: str) -> str:
    """Version courte d'une erreur, pour un message sur le téléphone."""
    if "Aucun modèle Gemini" in message:
        parties = message.split(" | ")
        if all("quota gratuit du jour" in partie for partie in parties):
            return "Le quota gratuit du jour de Gemini est atteint."
        return "Les serveurs de Gemini ne répondent pas pour le moment."
    return tronquer(message, 300)


def a_une_rubrique_meteo(effectifs: dict) -> bool:
    """Une rubrique de l'épisode lit la météo (et n'est pas suspendue) : il faut savoir où est l'auditeur."""
    suspendues = {r.get("cle") for r in effectifs.get("deroule") or [] if not r.get("actif", True)}
    return any("meteo" in (((r.get("recherche") or {}).get("sources")) or [])
               and not (r.get("rubrique") and r.get("id") in suspendues)
               for r in (effectifs.get("config_bot") or {}).get("regles") or [] if isinstance(r, dict))


def preparer_regles(effectifs: dict, cle: str, maintenant: dt.datetime, evenements: list[Evenement],
                    forcees: list[str] | None = None, vus: set[str] | None = None,
                    titres_actus: list[str] | None = None, lire_rubrique: Any = None,
                    ville_meteo: str = "") -> dict:
    """Rubriques du jour : sélection, vérification des conditions d'agenda et
    préparation des recherches (un appel au modèle léger), puis collecte.
    Les actus des rubriques évitent celles déjà racontées (« vus ») ; leurs titres
    sont ajoutés à « titres_actus » pour la mémoire. « ville_meteo » : le lieu du déplacement en cours,
    où se prévoit la météo à la place de la ville habituelle."""
    vus = set() if vus is None else vus
    titres_actus = [] if titres_actus is None else titres_actus
    config = effectifs.get("config_bot")
    if not config:
        return {}
    jour = maintenant.date()
    programmees, conditionnelles = moteur.selectionner(config, jour, forcees)
    # Rubrique suspendue dans le déroulé : la règle se repose aussi (sauf demande expresse).
    suspendues = {r.get("cle") for r in effectifs.get("deroule") or [] if not r.get("actif", True)}
    candidates = [r for r in programmees + conditionnelles
                  if r.get("_forcee") or not (r.get("rubrique") and r["id"] in suspendues)]
    if not candidates:
        return {}
    limite = debut_du_jour(maintenant) + dt.timedelta(days=31)

    def demander(systeme: str, entree: str, schema: dict) -> dict:
        return demander_json(systeme, entree, schema, effectifs["modeles_rapides"], cle, delai=90, tours=1)[0]

    # Une rubrique qui ne lit que certains agendas ne voit que leurs événements.
    plans, agendas = moteur.planifier_par_agendas(candidates, evenements, quand_court, jour,
                                                  effectifs["ville_habituelle"], demander, limite)
    sources = Sources(os.environ.get("TAVILY_API_KEY", ""))

    def actus(requete: str) -> list[str]:
        trouves = garder_nouveaux(chercher_actus(requete, effectifs, maintenant, lus_pour(4), 7), vus, 4)
        titres_actus.extend(a.titre for a in trouves)
        return [f"{a.source} — {a.titre}" + (f" : {a.resume}" if a.resume else "") for a in trouves]

    def flux_specialise(flux: dict) -> list[str]:
        """Un flux spécialisé (Réglages › Sources) coché dans la fiche : ses articles récents."""
        return [f"{a.titre}" + (f" : {a.resume}" if a.resume else "") + (f" ({a.lien})" if a.lien else "")
                for a in lire_flux_specialise(flux, maintenant, vus, titres_actus)]

    collectes = {}
    for regle in candidates:
        plan = plans.get(regle["id"]) or {}
        if not plan.get("applique"):
            journal(f"Rubrique {regle['id']} : condition non remplie aujourd'hui.")
            continue
        try:
            collectes[regle["id"]] = moteur.collecter(regle, plan, sources, jour, effectifs["ville_habituelle"], actus,
                                                      config=config, lire_flux=flux_specialise, agenda=agendas.get(regle["id"], []),
                                                      lire_rubrique=lire_rubrique, ville_meteo=ville_meteo)
            journal(f"Rubrique {regle['id']} appliquée ({regle.get('titre', '')}).")
        except Exception as erreur:          # une règle en panne ne bloque pas l'épisode
            journal(f"Rubrique {regle['id']} : collecte impossible ({type(erreur).__name__} : {erreur}).")
    if sources.credits_tavily:
        journal(f"Recherche web : {sources.credits_tavily} crédit(s) Tavily.")
    return collectes


def preparer_contenu(effectifs: dict, cle: str, maintenant: dt.datetime, urls: list[str],
                     memoire: dict, forcees: list[str] | None = None, lire_rubrique: Any = None) -> Contenu:
    """Rassemble l'agenda, les actus, les déplacements, les sujets à creuser et les rubriques."""
    remarques: list[str] = []
    horizon = max(effectifs["jours_agenda"], effectifs["horizon_prochain_evenement_jours"],
                  effectifs["jours_deplacements"])
    tous: list[Evenement] = []
    recents: list[Evenement] = []             # finis ces derniers jours : pour savoir s'il est déjà en voyage
    if urls:
        tous, problemes = lire_agendas(urls, effectifs, maintenant, horizon, recents)
        remarques += problemes
    else:
        journal("Aucun agenda configuré (ajoute-en un dans l'application, Réglages › Sources › Agendas).")
    fin_fenetre = debut_du_jour(maintenant) + dt.timedelta(days=effectifs["jours_agenda"])
    integrees = effectifs.get("sources_integrees") or {}
    # La rubrique Agenda (et la clôture) ne parle que des agendas qu'elle lit.
    du_jour = evenements_choisis(tous, integrees.get("agenda"))
    proches = [e for e in du_jour if e.debut < fin_fenetre]
    prochain = du_jour[0] if du_jour and not proches else None
    agenda = (resumer_agenda(proches, maintenant, prochain,
                             effectifs["horizon_prochain_evenement_jours"])
              if urls else "Agenda non configuré.")

    vus: set[str] = set()
    approfondissements = []
    if rubrique_active(effectifs, "approfondissements") and effectifs["a_approfondir"]:
        # Les flux cochés dans sa fiche : leurs articles qui parlent du sujet, en plus de la recherche.
        des_flux = articles_de_flux(effectifs, integrees.get("approfondissements"), maintenant, 14 * 24, 15)
        for demande in effectifs["a_approfondir"]:
            choisis = [a for a in des_flux if parle_de(a, demande["sujet"])]
            trouves = garder_nouveaux(choisis + chercher_actus(demande["sujet"], effectifs, maintenant, lus_pour(4), 14), vus, 4)
            approfondissements.append((demande, trouves))
    deja_racontes = articles_deja_traites(memoire, maintenant)
    journal(f"Mémoire : {len(deja_racontes)} actu(s) déjà racontée(s) ces {JOURS_MEMOIRE_ARTICLES} derniers jours, écartée(s).")
    vus |= deja_racontes                                  # pas deux fois la même actu sur plusieurs jours
    # Les déplacements se cherchent dans les agendas choisis dans leur fiche. On les repère aussi quand
    # l'Actu locale doit se taire pendant un voyage, même si la rubrique Mes déplacements est retirée.
    pour_deplacements = evenements_choisis(tous, integrees.get("deplacements"))
    prochain_deplacement = pour_deplacements[0] if pour_deplacements and not [
        e for e in pour_deplacements if e.debut < fin_fenetre] else None
    avec_deplacements = rubrique_active(effectifs, "deplacements")
    avec_locale = bool(effectifs["ville_habituelle"]) and rubrique_active(effectifs, "actu_locale")
    pause_locale_possible = avec_locale and bool(effectifs.get("locale_pause_deplacement"))
    deplacements = (reperer_deplacements(pour_deplacements, effectifs, cle, maintenant, prochain_deplacement,
                                         evenements_choisis(recents, integrees.get("deplacements")))
                    if pour_deplacements and (avec_deplacements or pause_locale_possible or a_une_rubrique_meteo(effectifs))
                    else [])
    en_voyage = [d for d in deplacements if d.get("en_cours")]
    # La météo suit l'auditeur : là où il est en déplacement aujourd'hui, sinon chez lui.
    ville_meteo = en_voyage[0]["lieu"] if en_voyage else ""
    if ville_meteo:
        journal(f"Météo : prévue pour {ville_meteo} (en déplacement), pas pour {effectifs.get('ville_habituelle') or 'chez lui'}.")
    if not avec_deplacements:
        deplacements = []
    web_deplacements = Sources(os.environ.get("TAVILY_API_KEY", ""))
    for deplacement in deplacements:
        deplacement["deja"] = lieu_deja_presente(memoire, deplacement, maintenant)
        sorties = sorties_du_moment(deplacement, effectifs, maintenant, web_deplacements)
        deplacement["articles"] = garder_nouveaux(sorties, vus, MAX_SORTIES) + garder_nouveaux(
            chercher_actus(deplacement["recherche"] or deplacement["lieu"], effectifs,
                           maintenant, lus_pour(4), 7), vus, 4)
    if web_deplacements.credits_tavily:
        journal(f"Sorties du moment : {web_deplacements.credits_tavily} crédit(s) Tavily.")
    titres_regles: list[str] = []
    collectes = preparer_regles(effectifs, cle, maintenant, tous, forcees, vus, titres_regles, lire_rubrique,
                                ville_meteo=ville_meteo)
    locales: list[Article] = []
    locales_deja_dites = False
    if pause_locale_possible and en_voyage:
        journal(f"Actu locale en pause : en voyage ({en_voyage[0]['lieu']}).")
        avec_locale = False
    if avec_locale:
        ville = effectifs["ville_habituelle"]
        # Assez d'articles pour le nombre de sujets voulu (plusieurs articles parlent souvent de la même chose).
        voulues = max(int(effectifs.get("locale_articles", 3)), int(effectifs.get("locale_sujets", 2)) + 2)
        heures_locales = float(effectifs.get("locale_fraicheur_heures", 168))
        lues: list[Article] = []
        for theme in (effectifs.get("locale_preferes") or [])[:3]:      # les thèmes préférés d'abord
            for article in chercher_actus(f"{ville} {theme}", effectifs, maintenant, 3, heures=heures_locales):
                article.etiquette = f"actu locale : {ville} · {theme}"
                lues.append(article)
        for article in articles_de_flux(effectifs, integrees.get("actu_locale"), maintenant, heures_locales, max(4, voulues)):
            article.etiquette = f"actu locale : {article.source}"          # un média local coché dans la fiche
            lues.append(article)
        for article in chercher_actus(ville, effectifs, maintenant, lus_pour(voulues), heures=heures_locales):
            article.etiquette = f"actu locale : {ville}"
            lues.append(article)
        locales = garder_nouveaux(lues, vus, voulues)
        locales_deja_dites = bool(lues) and not locales
    avec_actus = rubrique_active(effectifs, "actualites")
    ciblees = []
    recherches = [(sujet, f"centre d'intérêt : {sujet}") for sujet in effectifs["sujets_preferes"][:3]]
    generales, flux_en_panne = [], []
    if avec_actus:
        for requete, etiquette in recherches:
            for article in chercher_actus(requete, effectifs, maintenant, 3, heures=effectifs["fraicheur_heures"]):
                article.etiquette = etiquette
                ciblees.append(article)
        generales, flux_en_panne = lire_actualites(effectifs, maintenant)
    actualites = garder_nouveaux(ciblees, vus) + garder_nouveaux(generales, vus)
    actualites = actualites[:int(effectifs.get("articles_actus") or 40)]
    if avec_actus and flux_en_panne and not generales:
        remarques.append("actualités inaccessibles ce matin")

    numero = 1
    tous_articles: list[Article] = []
    groupes = ([("À creuser", a) for _, a in approfondissements]
               + [(f"Déplacements · {d['lieu']}", d["articles"]) for d in deplacements]
               + [("Actu locale", locales), (moteur.RUBRIQUES["actualites"], actualites)])
    for section, groupe in groupes:
        for article in groupe:
            article.section = section
            article.numero = numero
            numero += 1
            tous_articles.append(article)

    sections: list[tuple[str, str]] = []
    if approfondissements:
        lignes = []
        for demande, trouves in approfondissements:
            lignes.append(f"- « {demande['sujet']} » (demandé le {demande.get('demande_le', '?')})")
            lignes += [f"  {ligne_article(a, maintenant)}" for a in trouves] or [
                "  (aucun article récent trouvé : contexte général seulement, sans inventer de faits récents)"]
        sections.append(("À APPROFONDIR (demandé par l'auditeur)", "\n".join(lignes)))
    if deplacements:
        lignes = []
        for d in deplacements:
            pays = f" ({d['pays']})" if d["pays"] else ""
            lignes.append(f"- {d['lieu']}{pays} — {d['nature']}, {d['quand']}"
                          + (", en cours : il y est en ce moment" if d.get("en_cours") else "")
                          + f" (événement : « {d['evenement']} »)")
            if d.get("deja"):
                lignes.append(deja_presente_en_mots(d["deja"], maintenant))
            sorties = [a for a in d["articles"] if a.etiquette == ETIQUETTE_SORTIES]
            actus_lieu = [a for a in d["articles"] if a.etiquette != ETIQUETTE_SORTIES]
            if sorties:
                lignes.append(f"  Sorties du moment ({d.get('periode_sorties') or 'pendant son séjour'}"
                              + (f", sur place et à {d['alentours']}" if d.get("alentours") else "") + ") :")
                lignes += [f"    {ligne_article(a, maintenant)}" for a in sorties]
            else:
                lignes.append("  (aucune sortie datée trouvée pour ces dates : idées générales seulement)")
            lignes += [f"  {ligne_article(a, maintenant)}" for a in actus_lieu] or [
                "  (pas d'actualité nouvelle sur ce lieu)"]
        sections.append(("DÉPLACEMENTS", "\n".join(lignes)))
    if locales:
        sections.append((f"ACTU LOCALE ({effectifs['ville_habituelle']})",
                         "\n".join(ligne_article(a, maintenant) for a in locales)))
    elif locales_deja_dites:
        sections.append((f"ACTU LOCALE ({effectifs['ville_habituelle']})",
                         "Rien de nouveau : les nouvelles trouvées ont déjà été racontées dans les épisodes précédents. "
                         "Dis-le en une phrase, sans les répéter."))
    for identifiant_regle, collecte in collectes.items():
        sections.append((f"RUBRIQUE {identifiant_regle}", collecte.texte))
    if avec_actus:
        sections.append(("ACTUALITÉS DE CE MATIN (titres et résumés des flux)",
                         resumer_actualites(actualites, maintenant)))
    sections.append(("ÉPISODE PRÉCÉDENT", resumer_episode_precedent(memoire, maintenant)))
    if not tous_articles and not tous and not urls and not collectes:
        raise ErreurPodcast("Ni agenda ni actualités : rien à raconter ce matin.")
    actifs = {"deplacements": bool(deplacements), "approfondissements": bool(approfondissements),
              "actu_locale": bool(locales) or locales_deja_dites, "actualites": avec_actus}
    rubriques = moteur.deroule_du_jour({"deroule": effectifs.get("deroule")}, collectes, actifs)
    return Contenu(agenda, sections, proches, prochain, tous_articles, remarques, deplacements,
                   collectes, rubriques, titres_regles)


def identifiants_regles(texte: str) -> list[str]:
    return [x.upper() for x in re.split(r"[,;\s]+", texte or "") if re.fullmatch(r"[Rr]\d{1,4}", x)]


# Rubriques essentielles qu'on peut chercher à la demande (menu « ··· » de leur fiche).
RUBRIQUES_ESSENTIELLES = ("agenda", "deplacements", "actu_locale", "approfondissements", "actualites")
NOMS_ESSENTIELLES = {"agenda": "Agenda", "deplacements": "Mes déplacements", "actu_locale": "Actu locale",
                     "approfondissements": "À creuser", "actualites": "Actualités globales"}   # mêmes clés (un test compare)


def lecteur_historique(bot: Any, config: dict) -> Any:
    """Pour la source « historique d'une rubrique » : (titre, 14 derniers passages) que le bot a gardés."""
    def lire(identifiant: str) -> tuple[str, list[dict]]:
        propre = next((r for r in config.get("regles") or [] if r.get("id") == identifiant), None)
        titre = (propre or {}).get("titre") or NOMS_ESSENTIELLES.get(identifiant) or identifiant
        return titre, bot.rubrique(identifiant)[-14:]
    return lire


def identifiants_recherche(texte: str) -> list[str]:
    """Les règles (R5) ou les rubriques essentielles (actualites) d'une recherche."""
    trouves = []
    for x in re.split(r"[,;\s]+", texte or ""):
        if re.fullmatch(r"[Rr]\d{1,4}", x):
            trouves.append(x.upper())
        elif x.lower() in RUBRIQUES_ESSENTIELLES:
            trouves.append(x.lower())
    return trouves


def heure_plus(heure: str, minutes: int) -> str:
    try:
        h, m = (int(x) for x in heure.split(":")[:2])
    except (ValueError, AttributeError):
        return ""
    total = (h * 60 + m + minutes) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def main(arguments: list[str] | None = None) -> int:
    lectures.oublier()      # le relevé ne porte que sur cette exécution
    definir_jour_passe(None)
    analyseur = argparse.ArgumentParser(description="Génère et envoie le podcast du matin.")
    analyseur.add_argument("--sans-envoi", action="store_true",
                           help="ne confie rien au bot ; écrit le MP3 dans sortie/")
    analyseur.add_argument("--mode", default=os.environ.get("MODE", ""),
                           help="planifie, rattrapage, manuel ou filet (lancement par le bot ou par GitHub)")
    analyseur.add_argument("--date", default=os.environ.get("DATE_EPISODE", ""),
                           help="épisode d'un jour passé (AAAA-MM-JJ, 30 jours au plus) : rattrapage demandé dans l'application")
    analyseur.add_argument("--regles", default=os.environ.get("REGLES", ""),
                           help="règles à traiter aussi dans l'épisode, ex. R3,R5")
    analyseur.add_argument("--recherche", default=os.environ.get("RECHERCHE", ""),
                           help="résultats de recherche pour ces règles, ex. R5,R6")
    analyseur.add_argument("--format", default=os.environ.get("FORMAT", "") or "ecrit", choices=("ecrit", "plus", "audio", "point"),
                           help="résultats écrits (idées, lieux, liens), mini-podcast d'idées, "
                                "ou point (podcast d'état des lieux d'un sujet)")
    analyseur.add_argument("--echantillons", default=os.environ.get("ECHANTILLONS", ""),
                           help="extraits audio de ces voix, ex. Aoede,Kore")
    analyseur.add_argument("--agendas", action="store_true",
                           help="lit seulement les noms de tes agendas et les envoie au bot (liste à cocher)")
    options = analyseur.parse_args(arguments)
    mode = options.mode.strip().lower()
    if not mode and os.environ.get("RATTRAPAGE", "").strip().lower() == "true":
        mode = "rattrapage"
    forcees = identifiants_regles(options.regles)

    # Fin au plus tard, avant le délai du workflow (50 min) : un épisode écrit par un modèle
    # principal, même en retard, vaut mieux qu'un épisode à l'heure écrit par un modèle léger.
    global ECHEANCE
    ECHEANCE = time.monotonic() + DUREE_EXECUTION
    chemin_memoire = RACINE / FICHIER_MEMOIRE
    config_bot: dict | None = None
    export: dict | None = None
    try:
        reglages = charger_reglages(RACINE / "reglages.toml")
        # Le bot d'abord : il peut fournir les clés et agendas saisis dans l'application.
        bot = Bot(os.environ.get("BOT_URL", ""))
        export = bot.config() if bot.secret else None
        presents = secrets_presents()
        appliquees = appliquer_cles(export)
        if appliquees:
            journal("Depuis l'application : " + ", ".join(appliquees) + ".")
        reglages.update(decouvrir_modeles(reglages, os.environ.get("GEMINI_API_KEY", "").strip()))
        memoire = charger_memoire(chemin_memoire)
        charger_preferences(RACINE / FICHIER_PREFERENCES, memoire)
        maintenant = heure_actuelle(ZoneInfo(reglages["fuseau_horaire"]))
        debut = maintenant.strftime("%Y-%m-%dT%H:%M")
        aujourd_hui = maintenant.date().isoformat()
        cle = os.environ.get("GEMINI_API_KEY", "").strip()
        if not cle:
            raise ErreurPodcast("La clé Gemini manque : ajoute-la dans l'application (Réglages › Gemini) "
                                "ou en secret GEMINI_API_KEY sur GitHub.")
        if not options.sans_envoi and not bot.secret:
            raise ErreurPodcast("Le jeton GitHub du bot manque (secret BOT_GITHUB_TOKEN) : "
                                "personne à qui confier l'épisode.")

        # Réglages tenus par le bot ; à défaut, sa sauvegarde quotidienne.
        if export:
            journal(f"Réglages lus auprès du bot (version {export.get('version', '?')}).")
            # Pour l'écran Connexions : seuls l'épisode et les recherches reçoivent tous les secrets suivis ;
            # les extraits de voix et la lecture des agendas n'en ont qu'une partie (ils feraient croire
            # que Tavily ou l'agenda ont disparu).
            if not (options.echantillons or options.agendas):
                bot.evenement({"type": "secrets", "presents": presents})
        else:
            export = config_de_secours(RACINE / FICHIER_PREFERENCES)
            if export:
                journal("Bot injoignable : réglages de sa sauvegarde quotidienne (preferences.json).")
        config_bot = (export or {}).get("config")
        if config_bot and config_bot.get("pays") in pays_auditeur.PROFILS:
            # Le pays choisi dans l'application : fuseau, actualités, jours fériés, devise.
            # (Un bot d'avant ce réglage n'envoie pas de pays : reglages.toml garde la main.)
            pays_auditeur.definir_depuis_config(config_bot)
            profil = pays_auditeur.profil()
            reglages.update({"fuseau_horaire": profil["fuseau"], "pays_actus": profil["actus_pays"],
                             "langue_actus": profil["actus_langue"], "flux": profil["flux"]})
            maintenant = heure_actuelle(ZoneInfo(reglages["fuseau_horaire"]))
            aujourd_hui = maintenant.date().isoformat()
        # Rattrapage d'un jour passé (date touchée dans le calendrier des épisodes) : tout se prépare
        # comme ce matin-là (agenda, actus de ce jour, météo), l'épisode est rangé à cette date.
        horodatage = maintenant              # heure réelle : nom des fichiers et repère de l'épisode
        jour_passe = jour_de_rattrapage(options.date, maintenant)
        if jour_passe:
            maintenant = matin_du_jour(jour_passe, (export or {}).get("config") or {}, maintenant)
            aujourd_hui = jour_passe.isoformat()
            definir_jour_passe(maintenant)
            journal(f"Rattrapage : épisode du {date_longue(jour_passe)}, préparé comme ce matin-là.")
        if config_bot:
            config_bot = config_du_jour(config_bot, (export or {}).get("par_jour"), dt.date.fromisoformat(aujourd_hui))
        if export and not export.get("secours") and reglages.get("modeles_rapides"):
            bot.evenement({"type": "modeles", "rapides": reglages["modeles_rapides"]})   # le bot suit la liste à jour

        if options.agendas:
            urls = separer_urls(os.environ.get("CALENDAR_ICS_URL", ""))
            lire_agendas(urls, {**reglages, "agendas_exclus": []}, maintenant, 30)
            journal("Agendas : " + (", ".join(f"{a['nom']} ({a['nb']})" for a in AGENDAS_VUS) or "aucun"))
            if AGENDAS_VUS and bot.secret:
                bot.evenement({"type": "agendas", "liste": AGENDAS_VUS, "evenements": AGENDA_APERCU})
            return 0
        if options.echantillons or options.recherche:
            import recherche          # modes du bot : extraits de voix, résultats de recherche
            effectifs = (effectifs_depuis_bot(reglages, memoire, config_bot) if config_bot
                         else reglages_effectifs(reglages, memoire))
            if options.echantillons:
                return recherche.echantillons(options.echantillons, effectifs, cle, bot, options.sans_envoi)
            return recherche.lancer(identifiants_recherche(options.recherche), options.format, effectifs, cle,
                                    maintenant, bot, export or {}, options.sans_envoi)

        # Épisode programmé déjà parti (rattrapage, filet, double lancement) : rien à faire.
        deja_parti = (memoire.get("dernier_programme") == aujourd_hui
                      or (mode in ("rattrapage", "filet")
                          and (memoire.get("dernier_episode") or {}).get("date") == aujourd_hui)
                      or bool((export or {}).get("episode_envoye_aujourdhui")))
        if mode in ("planifie", "rattrapage", "filet") and deja_parti:
            journal("L'épisode du jour est déjà parti : rien à faire.")
            return 0
        if mode in ("rattrapage", "filet"):
            journal("L'épisode de ce matin n'est pas parti : nouvel essai "
                    + ("(rattrapage)." if mode == "rattrapage" else "(filet de sécurité de GitHub)."))

        # L'épisode.
        effectifs = (effectifs_depuis_bot(reglages, memoire, config_bot) if config_bot
                     else reglages_effectifs(reglages, memoire))
        urls = separer_urls(os.environ.get("CALENDAR_ICS_URL", ""))
        contenu = preparer_contenu(effectifs, cle, maintenant, urls, memoire, forcees,
                                   lecteur_historique(bot, config_bot or {}))
        if jour_passe:
            contenu.remarques.append(f"c'est l'épisode du {date_longue(jour_passe, False)}, préparé après coup "
                                     "à la demande de l'auditeur (il l'avait manqué) : agenda et actus de ce jour-là")
        if AGENDAS_VUS and export and not export.get("secours") and not options.sans_envoi:
            bot.evenement({"type": "agendas", "liste": AGENDAS_VUS, "evenements": AGENDA_APERCU})  # liste à cocher, aperçu
        script = ecrire_script(effectifs, cle, maintenant, contenu.agenda, contenu.sections,
                               contenu.remarques, contenu.rubriques, contenu.collectes)
        minutage: list[float] = []
        pcm, taux = synthetiser(script, effectifs, cle, minutage)
        chapitres = calculer_chapitres(script, minutage, contenu.rubriques)
        mp3 = encoder_mp3(pcm, taux, effectifs["debit_mp3_kbps"])
        duree = round(len(pcm) / (2 * taux))
        mp3 = etiquette_chapitres(chapitres_a_plat(chapitres), len(pcm) / (2 * taux) + 1.1, script["titre"]) + mp3
        journal(f"MP3 prêt : {duree // 60} min {duree % 60:02d} s, {len(mp3) / 1e6:.1f} Mo "
                f"(vitesse {effectifs['vitesse_parole']}).")

        nom_fichier = f"podcast-{aujourd_hui}.mp3"
        texte_script = "\n\n".join(f"{r['animateur']} : {r['texte']}" for r in script["repliques"])
        vignette = creer_pochette(maintenant.date(), script["titre"])
        if options.sans_envoi:
            dossier = RACINE / "sortie"
            dossier.mkdir(exist_ok=True)
            (dossier / nom_fichier).write_bytes(mp3)
            chapitres_texte = "\n".join(f"{minute_seconde(t)} {titre}" for t, titre in chapitres_a_plat(chapitres))
            (dossier / nom_fichier.replace(".mp3", ".txt")).write_text(
                f"{script['titre']}\n\n{chapitres_texte}\n\n{texte_script}\n", encoding="utf-8")
            if vignette:
                (dossier / nom_fichier.replace(".mp3", ".jpg")).write_bytes(vignette)
            journal(f"Écrit dans {dossier}/ (aucun envoi, mémoire inchangée).")
            return 0

        # Le bot garde le fichier (un an) : l'application et le flux privé le lisent chez lui.
        base_bot = f"{maintenant:%Y-%m}/{maintenant:%Y-%m-%d}-{horodatage:%H%M%S}"
        audio_bot = f"{base_bot}.mp3" if bot.deposer(f"{base_bot}.mp3", mp3, "audio/mpeg") else None
        pochette_bot = f"{base_bot}.jpg" if audio_bot and vignette and bot.deposer(f"{base_bot}.jpg", vignette, "image/jpeg") else None
        if not audio_bot:
            raise ErreurPodcast("Le bot n'a pas pu garder l'épisode : rien n'est parti (bot injoignable ?).")
        journal("Audio gardé par le bot ✅")

        details = [rid for rid, c in (contenu.collectes or {}).items() if moteur.est_recherche(c.regle)]
        avec_actus = any(c == "actualites" for c, _ in contenu.rubriques or [])
        nombre_sujets = min(len(script["sujets"]), int(effectifs["nombre_sujets"])) if avec_actus else 0
        evenement = {
            "type": "episode", "date": aujourd_hui, "titre": script["titre"],
            "sujets": script["sujets"][:nombre_sujets] if nombre_sujets else [],
            "transcription": texte_script[:20000],
            "chapitres": [[round(t), t_titre, *niveau] for t, t_titre, *niveau in chapitres],
            "regles": list(contenu.collectes or {}), "nombre_sujets": nombre_sujets,
            "mode": mode or "planifie", "debut": debut, "details": details, "duree": duree,
            "taille": len(mp3),
            "heure": maintenant.strftime("%H:%M"),
            "sources": [{"section": s, "titre": t, "url": u}
                        for s, t, u in sources_episode(script, contenu.articles, contenu.collectes)][:30],
            "audio": audio_bot, "pochette": pochette_bot,
            "rubriques": rubriques_pour_bot(script, contenu.rubriques, sources_episode(
                script, contenu.articles, contenu.collectes)),
            "ref": int(horodatage.strftime("%H%M%S")),   # distingue les épisodes d'un même jour
            "retro": bool(jour_passe),       # épisode d'un jour passé (rattrapage) : rangé à sa date
            "lectures": lectures.releve(),   # ce que chaque source a donné ce matin (Réglages › Sources)
        }
        if bot.evenement(evenement):
            journal("Bot prévenu : l'épisode est dans l'application (notification envoyée).")

        if jour_passe:
            # Un rattrapage ne touche ni au dernier épisode, ni aux sujets à creuser, ni au planning.
            retenir_articles(memoire, contenu.articles, set(script["sources"]), horodatage, contenu.titres_regles)
            sauver_memoire(chemin_memoire, memoire)
            return 0
        # Mémoire : sujets du jour ; demandes traitées.
        memoire["dernier_episode"] = {
            "date": aujourd_hui, "titre": script["titre"],
            "envoye_le": maintenant.strftime("%Y-%m-%dT%H:%M"),
            "sujets": script["sujets"],
            "deplacements": [d["lieu"] for d in contenu.deplacements],
            "regles": list(contenu.collectes or {}),
        }
        retenir_articles(memoire, contenu.articles, set(script["sources"]), maintenant, contenu.titres_regles)
        if contenu.deplacements:
            retenir_lieux(memoire, contenu.deplacements, script.get("idees") or [], maintenant)
        if mode != "manuel":
            memoire["dernier_programme"] = aujourd_hui
        memoire["a_approfondir"] = []
        # Débit réel de la voix, pour viser juste la prochaine fois (moyenne glissante).
        mots_dits = sum(len(re.sub(r"<[^>]*>|\|[^|]*\|", " ", r["texte"]).split())
                        for r in script["repliques"])
        if duree >= 30 and mots_dits >= 50:
            mesure = mots_dits / (duree / 60)
            debits = memoire.setdefault("debit_mots_minute", {})
            ancien = debits.get(effectifs["vitesse_parole"])
            nouveau = mesure if not isinstance(ancien, (int, float)) else (ancien + mesure) / 2
            debits[effectifs["vitesse_parole"]] = round(max(100, min(300, nouveau)))
            journal(f"Débit mesuré : {mesure:.0f} mots/min (vitesse {effectifs['vitesse_parole']}).")
        if script_mots_vises[0] >= 100 and mots_dits >= 50 and script_modele[0]:
            # Régulation par modèle : on a demandé vise / réglage mots et obtenu mots_dits ; si le modèle écrit court,
            # son réglage baisse (on lui demandera plus la prochaine fois), s'il déborde, il remonte (au-delà de 1).
            demandes, modele_ecrit = script_mots_vises[0], script_modele[0]
            taux = _borner_remplissage(remplissage_du_modele(effectifs, modele_ecrit) * mots_dits / demandes)
            mesures = memoire.get("remplissage_modeles")
            mesures = mesures if isinstance(mesures, dict) else {}
            ancien_taux = mesures.get(modele_ecrit)
            mesures[modele_ecrit] = round(taux if not isinstance(ancien_taux, (int, float)) else (ancien_taux + taux) / 2, 3)
            connus = set(effectifs.get("modeles_texte") or []) | set(effectifs.get("modeles_rapides") or []) | {modele_ecrit}
            memoire["remplissage_modeles"] = {m: v for m, v in mesures.items() if m in connus}
            journal(f"Remplissage de {modele_ecrit} : {mots_dits} mots écrits pour {demandes:.0f} visés "
                    f"(réglage {mesures[modele_ecrit]:.0%}).")
        sauver_memoire(chemin_memoire, memoire)
        return 0

    except Exception as erreur:
        message = str(erreur) if isinstance(erreur, ErreurPodcast) else \
            f"erreur inattendue ({type(erreur).__name__} : {erreur})"
        journal(f"ÉCHEC : {message}")
        # Envoi programmé raté alors qu'un rattrapage est prévu : on prévient sans alarmer.
        essai_suivant = ""
        if mode == "planifie" and config_bot and (config_bot.get("planning") or {}).get("rattrapage", True):
            delai = int(_borne((config_bot.get("planning") or {}).get("delai_rattrapage"), 20, 180, 60))
            essai_suivant = heure_plus(str((export or {}).get("heure_prevue_aujourdhui") or ""), delai)
        if options.sans_envoi or options.recherche or options.echantillons or options.agendas:
            essai_suivant = ""
        # Le bot prévient par notification (application), hors des modes annexes.
        if not (options.sans_envoi or options.recherche or options.echantillons or options.agendas):
            try:
                Bot(os.environ.get("BOT_URL", "")).evenement({
                    "type": "echec",
                    "titre": "⏳ Podcast du matin : raté pour l'instant" if essai_suivant else
                             ("⚠️ Épisode pas préparé" if mode == "manuel" else "⚠️ Pas d'épisode aujourd'hui"),
                    "message": (f"Nouvel essai automatique à {heure_lisible(essai_suivant)}. " if essai_suivant else "")
                               + raison_lisible(message)[:150],
                    "lectures": lectures.releve()})
            except Exception:
                pass
        if not isinstance(erreur, ErreurPodcast):
            raise
        if essai_suivant:
            print(f"::warning::Épisode raté, rattrapage prévu à {essai_suivant} : {message[:300]}")
            return 0       # pas d'e-mail d'échec de GitHub : le rattrapage s'en charge
        return 1


if __name__ == "__main__":
    # Le module est importé sous son nom, pour que les modes annexes (recherche.py)
    # partagent ses variables (échéance, etc.).
    import podcast
    sys.exit(podcast.main())
