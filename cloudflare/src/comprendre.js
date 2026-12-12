// Compréhension des messages : Gemini traduit ce que dit l'auditeur en
// opérations précises, que le code valide puis applique à la configuration.
//
// Principes (depuis 2026-10-21.9) :
// - un champ absent n'a jamais de valeur par défaut destructrice (une heure oubliée ne
//   coupe pas l'épisode : c'est une erreur, affichée) ;
// - la confirmation montrée à l'auditeur vient de ce que le code a appliqué, pas de la
//   phrase de Gemini ; un changement lourd attend son ✅ (voir « lourd ») ;
// - une rubrique demandée à la voix passe par le même catalogue et le même formulaire
//   que la fiche de l'application (miniapp.js : formulaireNeuf, enregistrerRubrique).

import {
  JOURS, NOMS_JOURS, REGLAGES, RUBRIQUES, SOURCES, TRANSPORTS, LONGUEURS, VOIX, VITESSES, TONS,
  CHEMINS_CONSIGNES, estListeConsignes,
  regler, supprimerRegle, heureValide, dateOuNull, placerRubriqueApres,
  nettoyerListe, LONGUEUR_CONSIGNE, normaliserTexte, etatRegle, decrirePeriode, nomRubrique, jourDeSemaine,
  heureParlee, dateCourte, nettoyerPlanning, fluxActus, profilPays, MODELES_RUBRIQUES,
  nomVoix, voixActive, trouverVoix, renommerVoix, activerVoix, choisirVoixJour, choisirFormatJour,
  INFOS_SOURCES, sourcesAuto, sourcesUtilisables, nomSource, RENDUS, minutesPoint, formatRecherche, sourceConnue, RUBRIQUES_A_CHERCHER,
} from "./config.js";
import { formulaireNeuf, formulaireDepuisRegle, enregistrerRubrique, PERIODES } from "./miniapp.js";

// Une demande « gratuite » : budget à 0.
export const GRATUIT = /gratuit|gratis|sans frais|(?<!\d)0\s*(?:chf|fr|francs?|€|eur|euros?)(?![a-z])|rien d[ée]penser|pas d['’]argent/i;

export const ACTIONS = [
  "regler", "ajouter_liste", "retirer_liste", "horaire", "exception", "retirer_exception", "pause", "retirer_pause",
  "approfondir", "nouvelle_regle", "modifier_regle", "supprimer_regle", "pause_regle", "reactiver_regle",
  "deplacer_rubrique", "activer_rubrique", "desactiver_rubrique", "ajouter_source", "retirer_source",
  "nommer_voix", "activer_voix", "desactiver_voix", "voix_jour", "format_jour",
  "nouvel_episode", "resultats", "assistant", "afficher", "annuler", "aucune",
];

const LISTES = ["actus.sujets_preferes", "actus.sujets_a_eviter", "actus.locale_preferes", "actus.locale_a_eviter",
  "consignes", ...CHEMINS_CONSIGNES];
// Un thème à éviter n'est plus un thème préféré de la même rubrique.
const PREFERES_DE = { "actus.sujets_a_eviter": "sujets_preferes", "actus.locale_a_eviter": "locale_preferes" };
const MENUS = ["reglages", "planning", "format", "voix", "deroule", "agenda", "actus", "consignes", "regles"];
const LONGUEURS_FORMULAIRE = ["aucune", ...Object.keys(LONGUEURS)];
// Couper au moins ce nombre de jours d'un coup demande une confirmation.
const JOURS_COUPES_LOURD = 3;

// Nom lisible d'une opération, pour les messages d'erreur.
const NOMS_ACTIONS = {
  regler: "Réglage", ajouter_liste: "Ajout", retirer_liste: "Retrait", horaire: "Horaire", exception: "Exception",
  retirer_exception: "Exception", pause: "Pause", retirer_pause: "Pause", approfondir: "À creuser",
  nouvelle_regle: "Nouvelle rubrique", modifier_regle: "Rubrique", supprimer_regle: "Suppression",
  pause_regle: "Rubrique", reactiver_regle: "Rubrique", deplacer_rubrique: "Déroulé", activer_rubrique: "Déroulé",
  desactiver_rubrique: "Déroulé", ajouter_source: "Source", retirer_source: "Source",
  nommer_voix: "Voix", activer_voix: "Voix", desactiver_voix: "Voix", voix_jour: "Animateurs du jour", format_jour: "Durée et ton du jour",
};

export function schemaOperations() {
  const texte = { type: "string" };
  const listeTextes = { type: "array", items: texte };
  const decrit = (schema, description) => ({ ...schema, description });
  return {
    type: "object",
    properties: {
      // En premier : écouter avant de décider.
      entendu: decrit(texte, "S'il a parlé : la transcription fidèle de son message vocal. S'il a écrit : vide."),
      operations: {
        type: "array",
        items: {
          type: "object",
          properties: {
            action: { type: "string", enum: ACTIONS },
            chemin: decrit({ type: "string", enum: Object.keys(REGLAGES) }, "Pour regler, ajouter_liste, retirer_liste."),
            valeur: decrit(texte, "Nouvelle valeur d'un réglage, élément d'une liste, sujet, source. Jamais une heure d'horaire ou d'exception."),
            jours: decrit(listeTextes, "Pour horaire, voix_jour et format_jour : codes des jours, ou [\"tous\"], [\"semaine\"], [\"weekend\"]."),
            duree_minutes: decrit({ type: "number" }, "Pour format_jour : durée de l'épisode ces jours-là, en minutes (2 à 12)."),
            ton: decrit({ type: "string", enum: Object.keys(TONS) }, "Pour format_jour : ton de l'épisode ces jours-là."),
            heure: decrit(texte, "Pour horaire et exception, OBLIGATOIRE : HH:MM, ou \"aucun\" seulement si l'auditeur ne veut pas d'épisode."),
            date: texte, du: texte, au: texte,
            id: decrit(texte, "Rubrique (R3) ; pour nommer_voix, activer_voix, desactiver_voix : la voix ou son prénom."),
            ids: decrit(listeTextes, "Rubriques ; pour voix_jour : une ou deux voix (ou prénoms), vide = animateurs habituels."),
            format: { type: "string", enum: ["ecrit", "audio"] },
            rubrique: texte, apres: texte,
            regle: {
              type: "object",
              properties: {
                modele: decrit({ type: "string", enum: MODELES_RUBRIQUES.map((m) => m.id) }, "Pour nouvelle_regle : le modèle du catalogue le plus proche."),
                titre: texte, consigne: texte,
                periode_type: { type: "string", enum: PERIODES },
                rendu: decrit({ type: "string", enum: RENDUS }, "Pour une recherche ponctuelle : point = recherche en podcast (un podcast qui répond à la demande : état des lieux d'un sujet, idées de sortie…) ; idees = recherche par écrit (des résultats à lire, avec leurs liens)."),
                minutes: decrit({ type: "number" }, "Pour un point : durée du podcast demandée, en minutes (3 si rien n'est dit)."),
                debut: texte, fin: texte, jours: listeTextes,
                condition_texte: texte, condition_moment: { type: "string", enum: ["jour_meme", "veille", "jours_avant"] },
                condition_n: { type: "number" },
                place: decrit(texte, "Clé de la rubrique (ou id R…) après laquelle elle passe."),
                longueur: { type: "string", enum: LONGUEURS_FORMULAIRE },
                sources: decrit({ type: "array", items: { type: "string" } }, "Catégories (actus, web…) ou outils de l'auditeur (flux:…, site:…, agenda:…), parmi ceux listés."),
                requetes: listeTextes,
                quoi: texte, avec_qui: texte, ages: texte, ou: texte, quand: texte,
                transport: { type: "string", enum: Object.keys(TRANSPORTS) },
                budget_max: { type: "number" }, budget_unite: { type: "string", enum: ["personne", "total"] },
                budget_transport_inclus: { type: "boolean" },
                inclure: listeTextes, exclure: listeTextes, attendu: texte,
                jours_avant: { type: "number" },
                importance: { type: "string", enum: ["normale", "prioritaire"] },
              },
            },
          },
          required: ["action"],
        },
      },
      reponse: decrit(texte, "Seulement ce qui s'ajoute aux changements : réponse à une question, demande impossible et pourquoi. Vide sinon."),
      questions: decrit(listeTextes, "Après nouvelle_regle seulement : 1 à 3 questions courtes sur les champs encore vides qui amélioreraient vraiment la rubrique ou la recherche. Vide si rien d'utile ne manque ou sans création."),
    },
    required: ["entendu", "operations", "reponse", "questions"],
  };
}

export function consigneComprehension(config, ctx) {
  const adresse = config.voix.tutoiement ? "en tutoyant l'auditeur" : "en vouvoyant l'auditeur";
  const voix = VOIX.map(([nom, style, genre]) => `${nom}${nomVoix(config.voix, nom) !== nom ? ` « ${nomVoix(config.voix, nom)} »` : ""} (${style}, ${genre === "f" ? "féminine" : "masculine"}${voixActive(config.voix, nom) ? "" : ", pas utilisée"})`).join(", ");
  return `Tu es l'assistant de réglage d'un podcast audio matinal personnel, en français. Tu traduis chaque message de l'auditeur (écrit ou vocal) en opérations précises sur ses réglages. C'est l'application qui applique les opérations et annonce elle-même ce qui a changé.

Aujourd'hui : ${NOMS_JOURS[jourDeSemaine(ctx.aujourdHui)]} ${ctx.aujourdHui}. Codes des jours : lun, mar, mer, jeu, ven, sam, dim. Écris toujours les dates au format AAAA-MM-JJ (calcule « demain », « samedi prochain », « la semaine prochaine » d'après la date du jour) et les heures au format HH:MM.

ENTENDU : si le message est vocal, écris d'abord dans « entendu » ce que l'auditeur a dit, mot pour mot. S'il a écrit, laisse « entendu » vide.

OPÉRATIONS (champ « action ») :
- regler : change un réglage simple. chemin parmi la liste ci-dessous, valeur = nouvelle valeur (texte). Pas pour les listes ni pour l'horaire.
- ajouter_liste / retirer_liste : ajoute ou retire UN élément d'une liste. chemin parmi ${LISTES.join(", ")} ; valeur = l'élément.
  CONSIGNES : une consigne qui concerne une rubrique fournie va dans SA liste, consignes_rubriques.<clé> (« dans l'agenda, ne parle de la piscine que la veille » → consignes_rubriques.agenda ; « pas de faits divers dans les actualités » → consignes_rubriques.actualites) ; « consignes » ne garde que le style de tout l'épisode (« plus d'humour le vendredi »). Les thèmes d'actualité vont dans les listes de thèmes : actus.sujets_* pour les actualités globales, actus.locale_* pour l'actu locale.
- horaire : heure d'envoi de l'épisode. jours = liste de codes (ou ["tous"], ["semaine"] pour lun-ven, ["weekend"]) ; heure = HH:MM. L'heure va TOUJOURS dans « heure », jamais dans « valeur ». heure = "aucun" seulement si l'auditeur demande de ne PAS avoir d'épisode ces jours-là.
- exception : un jour précis. date ; heure = HH:MM, ou "aucun" pour pas d'épisode ce jour-là.
- retirer_exception : date.
- pause : aucun épisode du (du) au (au), dates incluses.
- retirer_pause : du (date de début de la pause à retirer).
- approfondir : valeur = sujet à développer dans le PROCHAIN épisode seulement.
- nouvelle_regle : crée une rubrique (objet « regle », voir plus bas). Dans l'interface, ce que le code appelle « règle » s'appelle « rubrique ».
- modifier_regle : id (ex. "R3") + les champs de « regle » à changer, et seulement eux.
- supprimer_regle / pause_regle / reactiver_regle : id. Les rubriques sont numérotées R1, R2… (liste plus bas).
- deplacer_rubrique : rubrique (clé ou id) ; apres = clé ou id après lequel la placer ("debut" pour la mettre en premier).
- activer_rubrique / desactiver_rubrique : rubrique (clé ou id).
- nommer_voix : donne un prénom à une voix (chaque voix est un animateur possible, appelé par ce prénom). id = la voix ou son prénom actuel ; valeur = le nouveau prénom (vide : elle reprend son nom de voix).
- activer_voix / desactiver_voix : id = la voix ou son prénom. Une voix désactivée n'anime plus aucun épisode.
- voix_jour : qui présente certains jours de la semaine (mode « selon le jour », chemin voix.mode = jours). jours = codes ; ids = une ou deux voix ou prénoms (vide : les animateurs habituels).
- format_jour : durée et/ou ton de l'épisode certains jours de la semaine seulement (« 10 minutes le samedi », « plus léger le week-end » → ton) ; passe en mode « selon le jour » (format.mode = jours). jours = codes ; duree_minutes et/ou ton. Pour tous les jours à la fois, regler format.duree_minutes ou format.ton (les habituels, repris par les jours sans réglage propre).
- ajouter_source : un média de plus pour les Actualités globales ; valeur = nom du média ou adresse de son flux RSS. retirer_source : les Actualités globales ne le lisent plus ; valeur = nom du flux (ils lisent : ${fluxActus(config).map((f) => f.nom).join(", ") || "rien"}).
- nouvel_episode : REFAIT l'épisode du jour en entier. Seulement si l'auditeur demande explicitement un nouvel épisode ou de refaire son podcast du jour. ids = rubriques à traiter spécialement (facultatif).
- resultats : relancer tout de suite la recherche d'une ou plusieurs rubriques existantes. ids, format = "ecrit" ou "audio".
- assistant : l'auditeur veut organiser une activité ou une sortie mais il manque des informations (qui, où, quand, transport, budget…). valeur = son message résumé. N'utilise PAS nouvelle_regle dans ce cas.
- afficher : l'auditeur veut voir quelque chose. valeur parmi ${MENUS.join(", ")}, ou "regle:R3".
- annuler : annuler le dernier changement.
- aucune : rien à changer (question, remerciement…).

RÉGLAGES SIMPLES (chemin → valeurs) :
${Object.entries(REGLAGES).filter(([c]) => !LISTES.includes(c)).map(([c, d]) => `- ${c} : ${d.gemini || d.nom}`).join("\n")}
Valeurs : vitesse parmi ${VITESSES.join(", ")} (« plus lentement » = un cran plus lent) ; ton parmi ${Object.keys(TONS).join(", ")} ; planning.feries parmi normal, dimanche (horaire du dimanche), aucun.
Voix disponibles (nom de la voix, « prénom » donné par l'auditeur) : ${voix}. Les animateurs s'appellent par le prénom de leur voix ; « au hasard » (voix.mode = aleatoire) tire parmi les voix utilisées.

RUBRIQUES : une rubrique est un passage de l'épisode avec ses propres paramètres. Pour en créer une, choisis d'abord dans « modele » le modèle du catalogue le plus proche :
${MODELES_RUBRIQUES.map((m) => `- ${m.id} : ${m.titre} — ${m.texte}`).join("\n")}
Le modèle règle déjà la place, la longueur et les sources : ne remplis que ce que l'auditeur précise. Champs de « regle » :
- titre (court, 2 à 5 mots) et consigne (ce que les animateurs doivent dire ou faire, en une ou deux phrases claires) : toujours les DEUX, une rubrique sans consigne est refusée, sauf pour prenom, journee et meteo si l'auditeur ne précise rien. Ce sont TES mots, pas les siens : le titre nomme le sujet (« Optique et innovations », pas « crée une rubrique sur… ») et la consigne résume pour les animateurs tout ce qu'il a précisé (sujet, angle, détails utiles), rédigée comme une consigne (« Présentez chaque matin… »). Ne recopie JAMAIS sa phrase, ni ses formules de demande (« je voudrais », « crée », « ajoute une rubrique », « tu peux »), ni ce qui sert à la régler (jours, heure, place, durée : ces champs ont les leurs).
- periode_type : toujours | dates (debut/fin) | jours (jours = codes) | une_fois (prochain épisode) | ponctuelle (recherche hors podcast, résultats à part)
- condition_texte : si la rubrique dépend de l'agenda (« un match de foot ») ; condition_moment : jour_meme | veille | jours_avant (+ condition_n)
- place : clé ou id après lequel elle passe (seulement si l'auditeur le dit) ; longueur : ${LONGUEURS_FORMULAIRE.join(" | ")} (aucune = glissée dans l'épisode, sans passage à elle)
- sources : où la rubrique cherche son contenu, au moins une, d'après le sujet (le modèle en a déjà par défaut : n'en donne que si l'auditeur en cite ou si le sujet en demande d'autres). Choix : ${Object.keys(SOURCES).filter((s) => !(config.sources?.coupees || []).includes(s)).map((s) => `${s} (${SOURCES[s]} : ${INFOS_SOURCES[s].apporte.replace(/\.$/, "")})`).join(" ; ")}
  Ses outils, quand il les nomme (« avec le flux du labo », « seulement mon agenda Sport ») : ${[
    ...(config.sources?.flux || []).map((f) => `flux:${f.id} (flux « ${f.nom} »)`),
    ...(config.sources?.sites || []).map((x) => `site:${x.id} (site ${x.nom}, ${x.domaine} : la recherche web s'y limite)`),
    ...(ctx.agendas || []).map((a) => `agenda:${a.id} (seulement l'agenda « ${a.nom} » ; « agenda » = tous)`),
    ...config.regles.filter((r) => r.periode?.type !== "ponctuelle").map((r) => `rubrique:${r.id} (l'historique de « ${r.titre} » : ce qu'elle a raconté dans les derniers épisodes)`),
    ...RUBRIQUES_A_CHERCHER.map((c) => `rubrique:${c} (l'historique de « ${RUBRIQUES[c]} » : ce qu'elle a raconté dans les derniers épisodes)`),
  ].join(" ; ") || "aucun"}
- requetes : recherches web utiles (courtes)
- pour une activité ou une sortie : quoi, avec_qui, ages, ou, quand, transport, budget_max, budget_unite (personne | total), budget_transport_inclus, inclure, exclure, attendu, jours_avant (combien de jours avant en parler)
- importance : normale | prioritaire
Une information exacte (saint du jour, jour férié, météo, horaire de train) doit venir d'une source, pas de tes connaissances.

RECHERCHE OU RUBRIQUE : une RECHERCHE est ponctuelle (onglet Recherches, faite une fois, hors épisode) ; une RUBRIQUE revient dans l'épisode. « fais une recherche sur… », « une nouvelle recherche », « cherche-moi… », « trouve-moi… », « recherche des idées de… » = nouvelle_regle avec periode_type ponctuelle, JAMAIS une rubrique de l'épisode. Ne crée une rubrique (periode_type toujours, jours, dates, une_fois) que si l'auditeur parle d'une rubrique, de son épisode ou de son podcast du matin, ou d'un rendez-vous qui revient (« chaque matin », « tous les lundis », « demain dans mon épisode »).

PODCAST PONCTUEL SUR UN SUJET : « fais-moi un podcast de 3 minutes sur les retards CFF en ce moment », « fais le point sur… », « résume-moi où en est… » = UNE seule opération nouvelle_regle avec periode_type ponctuelle, rendu point, minutes = la durée demandée, consigne = le sujet et l'angle (état des lieux à l'heure actuelle), sources adaptées (actus, web, transports pour les trains…) ; « résume-moi ce que la rubrique X a raconté » = pour seule source l'historique de cette rubrique (rubrique:…). Il est fabriqué et envoyé tout seul : n'ajoute JAMAIS nouvel_episode, resultats, ni regler format.duree_minutes (c'est la durée de l'épisode quotidien, à ne changer que si l'auditeur parle de son épisode habituel). rendu idees : quand l'auditeur veut des résultats à lire (une liste d'idées de sortie, d'activités, de cadeaux, d'articles) plutôt qu'un podcast à écouter.

RUBRIQUES INTÉGRÉES DU DÉROULÉ (clés) : ${Object.entries(RUBRIQUES).map(([c, n]) => `${c} (${n})`).join(", ")}.

Si un message contient plusieurs demandes, renvoie plusieurs opérations. Ne change que ce qui est demandé. Si une information indispensable manque (une heure, une date), ne devine pas : n'émets pas l'opération et demande-la dans « reponse ».
QUESTIONS : à chaque nouvelle_regle, regarde les champs restés vides et pose dans « questions » 1 à 3 questions courtes, ${adresse}, sur ceux qui changeraient vraiment le résultat (sortie ou idées : où, quand, avec qui et quels âges, budget, transport ; recherche en podcast : angle, région ou pays, durée ; rubrique de l'épisode : quels jours, à quel moment de l'épisode, quelle longueur, sources particulières). Ne demande jamais ce qui est déjà dit ou que le modèle règle déjà bien ; vide si rien d'utile ne manque. La rubrique est créée quand même : les questions servent seulement à l'affiner.

reponse : vide si tout est traduit en opérations (l'application annonce elle-même les changements, ne les récapitule pas). Sinon une ou deux phrases, ${adresse} : réponse à une question, ou ce qui est impossible et pourquoi.`;
}

export function contexteComprehension(config, ctx) {
  const regles = config.regles.map((r) => `${r.id} « ${r.titre} » — ${decrirePeriode(r.periode)} — ${etatRegle(r, ctx.aujourdHui)}`
    + `${r.rubrique ? ` — après ${r.rubrique.apres}, ${r.rubrique.longueur}` : r.periode.type === "ponctuelle" ? "" : " — glissée"} — consigne : ${r.consigne.slice(0, 120)}`).join("\n") || "(aucune)";
  const planning = JOURS.map((j) => `${j} ${config.planning.jours[j] || "aucun"}`).join(", ");
  const sujets = ctx.dernierEpisode?.sujets?.map((s, i) => `${i + 1}. ${s}`).join("; ") || "(pas encore d'épisode)";
  return `RÉGLAGES ACTUELS (JSON) :
${JSON.stringify({ format: config.format, voix: config.voix, agenda: config.agenda, actus: { ...config.actus, flux_lus: fluxActus(config).map((f) => f.nom) }, consignes: config.consignes, consignes_rubriques: config.consignes_rubriques })}
Planning : ${planning}. Rattrapage : ${config.planning.rattrapage ? `${config.planning.delai_rattrapage} min après l'heure prévue` : "désactivé"}. Exceptions : ${JSON.stringify(config.planning.exceptions)}. Pauses : ${JSON.stringify(config.planning.pauses)}.
Déroulé : ${config.deroule.map((r) => `${r.cle}${r.actif ? "" : " (désactivé)"}`).join(" → ")}
Rubriques :
${regles}
Sujets du dernier épisode : ${sujets}
${ctx.aPreciser ? `
À L'INSTANT : ${ctx.aPreciser.recherche ? "la recherche" : "la rubrique"} ${ctx.aPreciser.id} « ${ctx.aPreciser.titre} » vient d'être créée, et tu as demandé : ${ctx.aPreciser.questions.join(" ")}
Si le message y répond, même en quelques mots (« avec ma femme », « 50 francs max », « le samedi », « non c'est bon »), c'est modifier_regle id ${ctx.aPreciser.id} avec ce qu'il précise (rien si « c'est bon »), PAS une nouvelle rubrique ni une nouvelle recherche.
` : ""}
Message de l'auditeur :`;
}

// ─────────────────────────── rubriques : formulaire ─────────────────────────

const rempli = (v) => v !== undefined && v !== null && String(v).trim() !== "";

// Reporte sur le formulaire de la fiche ce que Gemini a compris (seulement ce qui est dit).
export function completerFormulaire(f, r = {}, texte = "") {
  if (rempli(r.titre)) f.titre = String(r.titre).trim();
  else if (rempli(r.rubrique_titre) && !rempli(f.titre)) f.titre = String(r.rubrique_titre).trim();
  if (rempli(r.consigne)) f.consigne = String(r.consigne).trim();
  // Période. Des dates illisibles ne remplacent pas la période existante.
  const joursDits = Array.isArray(r.jours) && r.jours.length ? joursDepuisTexte(r.jours) : [];
  if (rempli(r.periode_type) || rempli(r.debut) || rempli(r.fin) || joursDits.length) {
    const type = PERIODES.includes(r.periode_type) ? r.periode_type : rempli(r.debut) || rempli(r.fin) ? "dates" : joursDits.length ? "jours" : f.periode.type;
    const debut = dateOuNull(r.debut), fin = dateOuNull(r.fin);
    if (!(type === "dates" && !debut && !fin)) {
      f.periode = { type, debut: debut || "", fin: fin || "", jours: type === "jours" ? (joursDits.length ? joursDits : f.periode.jours || []) : [] };
    }
  }
  if (rempli(r.condition_texte)) {
    f.condition = { texte: String(r.condition_texte).trim(), moment: r.condition_moment || f.condition?.moment || "jour_meme",
                    n: Number(r.condition_n) || f.condition?.n || 1 };
  }
  // Place et longueur du passage (anciens noms acceptés : rubrique_apres, rubrique_longueur).
  const place = rempli(r.place) ? r.place : r.rubrique_apres;
  const longueur = rempli(r.longueur) ? r.longueur : r.rubrique_longueur;
  if (rempli(place)) {
    const p = String(place).trim();
    const cle = RUBRIQUES[p] ? p : /^r\d+$/i.test(p) ? p.toUpperCase() : Object.keys(RUBRIQUES).find((k) => normaliserTexte(RUBRIQUES[k]) === normaliserTexte(p));
    if (cle) f.place = cle;
  }
  if (LONGUEURS_FORMULAIRE.includes(longueur)) f.longueur = longueur;
  if (RENDUS.includes(r.rendu)) f.rendu = r.rendu;
  if (typeof r.minutes === "number" && r.minutes > 0) f.minutes = minutesPoint(r.minutes);
  else if ((rempli(place) || rempli(r.rubrique_titre)) && f.longueur === "aucune") f.longueur = "courte";   // une place dite = un passage
  // Sources : celles que Gemini donne remplacent (modification) ; une nouvelle rubrique les
  // ajoute à celles de son modèle (nouvelleRubrique).
  const sources = (Array.isArray(r.sources) ? r.sources : []).filter(sourceConnue);
  if (sources.length) f.sources = sources;
  // Détails d'une sortie ou d'une recherche.
  for (const cle of ["quoi", "avec_qui", "ages", "ou", "quand", "attendu"]) if (rempli(r[cle])) f.fiche[cle] = String(r[cle]).trim();
  if (TRANSPORTS[r.transport] && r.transport !== "peu_importe") f.transport = r.transport;        // « peu importe » = aucun critère
  // Gemini met parfois 0 à un nombre non précisé : « gratuit » doit avoir été dit.
  if (typeof r.budget_max === "number" && r.budget_max >= 0 && (r.budget_max > 0 || GRATUIT.test(texte))) f.budget.max = r.budget_max;
  if (r.budget_unite === "personne" || r.budget_unite === "total") f.budget.unite = r.budget_unite;
  if (typeof r.budget_transport_inclus === "boolean") f.budget.transport_inclus = r.budget_transport_inclus;
  for (const cle of ["inclure", "exclure"]) if (Array.isArray(r[cle]) && r[cle].length) f[cle] = nettoyerListe([...(f[cle] || []), ...r[cle]], 8);
  if (Array.isArray(r.requetes) && r.requetes.length) f.requetes = r.requetes;
  if (typeof r.jours_avant === "number" && (r.jours_avant > 0 || /m[êe]me jour|jour m[êe]me/i.test(texte))) f.jours_avant = r.jours_avant;
  if (r.importance === "prioritaire" || r.importance === "normale") f.prioritaire = r.importance === "prioritaire";
  return f;
}

// ───────────── titre et consigne rédigés (jamais la phrase de l'auditeur) ─────────────
// Une formule de demande au début d'un texte : c'est la phrase de l'auditeur, pas une consigne.
const FORMULE_DEMANDE = /^\s*(?:(?:est-ce que|stp|s'il te pla[iî]t|bonjour|salut)\b[\s,]*)*(?:tu peux|peux-tu|pourrais-tu|tu pourrais|je (?:veux|voudrais|souhaite|souhaiterais|aimerais)|j'aimerais|il faudrait|cr[ée]e|cr[ée]er|ajoute|ajouter|rajoute|fais|faire|mets|mettre|on (?:ajoute|cr[ée]e|fait))\b/i;
const motsDe = (t) => normaliserTexte(t).split(/[^a-z0-9]+/).filter((m) => m.length > 2);

// Vrai si le texte est (presque) la phrase de l'auditeur : formule de demande, ou mêmes mots.
export function recopie(texte, message) {
  if (!rempli(texte)) return false;
  if (FORMULE_DEMANDE.test(texte)) return true;
  if (!rempli(message) || message === "(vocal)") return false;
  const t = normaliserTexte(texte).replace(/[^a-z0-9 ]/g, ""), m = normaliserTexte(message).replace(/[^a-z0-9 ]/g, "");
  if (t === m || (t.length >= 30 && m.includes(t))) return true;
  const mt = motsDe(texte), mm = new Set(motsDe(message));
  if (mt.length < 6) return false;
  return mt.filter((x) => mm.has(x)).length / mt.length >= 0.9 && mt.length >= 0.7 * mm.size;
}

// Les rubriques créées dont le titre ou la consigne manque ou recopie la demande : à faire rédiger.
export function rubriquesARediger(operations, message) {
  return (operations || []).filter((op) => op && op.action === "nouvelle_regle" && op.regle && typeof op.regle === "object"
    && !["prenom", "journee", "meteo"].includes(op.regle.modele)
    && (!rempli(op.regle.consigne) || recopie(op.regle.consigne, message) || !rempli(op.regle.titre)
        || recopie(op.regle.titre, message) || String(op.regle.titre).length > 50));
}

// Consigne et schéma de la rédaction : un titre et une consigne tirés de ce que l'auditeur a dit.
export const CONSIGNE_REDACTION = `Tu rédiges une rubrique de podcast matinal à partir de la demande d'un auditeur (écrite ou transcrite d'un vocal).
Donne :
- titre : 2 à 5 mots qui nomment le sujet, comme un titre de chronique (pas de verbe à l'impératif, pas de « rubrique », pas de date ni d'heure) ;
- consigne : une ou deux phrases adressées aux animateurs (« Présentez… », « Faites le point sur… ») qui résument tout ce que l'auditeur a précisé : sujet, angle, ton, détails utiles. Reformule avec tes mots : ne recopie pas sa phrase ni ses formules (« je voudrais », « crée », « peux-tu »). Laisse de côté ce qui règle la rubrique (jours, heure, place dans l'épisode, durée).
Réponds en français.`;
export function schemaRedaction() {
  return { type: "object", properties: { titre: { type: "string" }, consigne: { type: "string" } }, required: ["titre", "consigne"] };
}
// Ce qu'on envoie à la rédaction : la demande et ce que la compréhension en a déjà tiré.
export function contenuRedaction(message, regle) {
  const utile = Object.fromEntries(Object.entries(regle || {}).filter(([, v]) => rempli(v) || (Array.isArray(v) && v.length)));
  return `Demande de l'auditeur : « ${String(message || "").slice(0, 1500)} »\nDéjà compris : ${JSON.stringify(utile).slice(0, 1500)}`;
}
// Applique la rédaction à l'opération, si elle est bonne (ni vide ni recopiée).
export function appliquerRedaction(regle, redaction, message) {
  const titre = String(redaction?.titre || "").replace(/^[«"\s]+|[»"\s.]+$/g, "").trim().slice(0, 50);
  const consigne = String(redaction?.consigne || "").replace(/\s+/g, " ").trim().slice(0, 400);
  if (rempli(consigne) && !recopie(consigne, message)) regle.consigne = consigne;
  if (rempli(titre) && !recopie(titre, message)) regle.titre = titre;
}

// La demande sans ses formules (« je voudrais une rubrique qui… »), en dernier recours si la rédaction échoue.
export function sujetDeLaDemande(message) {
  let t = String(message || "").replace(/\s+/g, " ").trim();
  for (let i = 0; i < 3; i++) {
    t = t.replace(FORMULE_DEMANDE, "").replace(/^[\s,]*(?:-?moi\s+|me\s+|nous\s+)?(?:une?|la|le|des)?\s*(?:nouvelle\s+)?(?:rubrique|chronique|section|partie|podcast)?\s*(?:quotidienne|chaque (?:jour|matin))?\s*(?:qui (?:parle|parlerait|parlera) (?:des|du|de la|de|d')|qui|pour|sur|avec|à propos (?:des|du|de la|de|d')|concernant)?\s*/i, "").trim();
  }
  t = t.replace(/[.!?]+$/, "");
  return t.charAt(0).toLowerCase() + t.slice(1);
}

// Titre court tiré de la consigne, quand Gemini n'en donne pas.
function titreDepuisConsigne(consigne) {
  const mots = String(consigne || "").replace(/[.!?;:].*$/, "").split(/\s+/).filter(Boolean);
  let titre = "";
  for (const mot of mots) { if ((`${titre} ${mot}`).trim().length > 40) break; titre = `${titre} ${mot}`.trim(); }
  return titre.charAt(0).toUpperCase() + titre.slice(1);
}

function nouvelleRubrique(config, r = {}, ctx) {
  const modele = MODELES_RUBRIQUES.find((m) => m.id === r.modele) || MODELES_RUBRIQUES.find((m) => m.id === "libre");
  const ponctuelle = r.periode_type === "ponctuelle";
  const f = formulaireNeuf(config, modele.id, ponctuelle, ponctuelle ? renduPonctuel(r, modele) : "idees");
  if (!modele.pret) { f.titre = ""; f.consigne = ""; }     // titre et consigne du modèle à compléter : c'est à l'auditeur de les dire
  const parDefaut = [...f.sources];
  completerFormulaire(f, r, ctx.message);
  // Une recherche sur l'historique d'une rubrique ne lit que lui, sans les sources par défaut (web, actus).
  if (!(ponctuelle && f.sources.some((x) => x.startsWith("rubrique:")))) f.sources = [...new Set([...parDefaut, ...f.sources])];
  // Sans consigne rédigée (Gemini ne l'a pas donnée, la rédaction a échoué) : le sujet de la demande,
  // sans ses formules, plutôt que de refuser la rubrique ; jamais la phrase telle quelle.
  if ((!rempli(f.consigne) || recopie(f.consigne, ctx.message)) && rempli(ctx.message) && ctx.message !== "(vocal)") {
    const sujet = sujetDeLaDemande(ctx.message);
    if (rempli(sujet)) f.consigne = `Présentez ${rempli(f.titre) && !recopie(f.titre, ctx.message) ? `« ${f.titre} »` : "ce sujet"} : ${sujet}.`.replace(/\s+/g, " ").slice(0, 400);
  }
  if (!rempli(f.consigne)) throw new Error("je n'ai pas compris ce que la rubrique doit dire");
  if (!rempli(f.titre) || recopie(f.titre, ctx.message)) f.titre = titreDepuisConsigne(rempli(ctx.message) && ctx.message !== "(vocal)" ? sujetDeLaDemande(ctx.message) : f.consigne);
  // Où elle cherche : le modèle ou Gemini l'ont dit ; sinon d'après le sujet. Toujours affiché.
  if (!sourcesUtilisables(f.sources, config).length) {
    f.sources = sourcesAuto({ titre: f.titre, consigne: f.consigne, fiche: f.fiche, condition: f.condition && f.condition.texte ? f.condition : null }, config);
  }
  const regle = enregistrerRubrique(config, f, null, ctx.aujourdHui, ctx.message);
  return regle;
}

// Ce que rend une recherche ponctuelle demandée en mots, quand Gemini ne le dit pas : des idées
// pour une sortie (modèle sortie, budget, compagnie…), sinon un point sur le sujet.
function renduPonctuel(r, modele) {
  if (RENDUS.includes(r.rendu)) return r.rendu;
  const sortie = modele.id === "sortie" || ["avec_qui", "ages", "budget_max"].some((c) => rempli(r[c]))
    || (Array.isArray(r.sources) && r.sources.some((x) => x === "lieux" || x === "wikivoyage"));
  return sortie ? "idees" : "point";
}

// « cherche dans : Google Actualités, Recherche web »
export function sourcesEnMots(config, regle) {
  const noms = sourcesUtilisables(regle.recherche?.sources || [], config).map((s) => nomSource(s, config));
  return noms.length ? `cherche dans : ${noms.join(", ")}` : "aucune source";
}

// Où passe une rubrique, en mots.
export function decrirePlace(config, regle) {
  if (regle.periode.type === "ponctuelle") return regle.recherche?.rendu === "point"
    ? `recherche en podcast de ${regle.recherche.minutes || 3} min, hors épisode` : "recherche par écrit, hors podcast";
  if (!regle.rubrique) return "glissée dans l'épisode";
  return `après ${nomRubrique(config, regle.rubrique.apres)}`;
}

export function joursDepuisTexte(jours) {
  const resultat = new Set();
  for (const brut of jours) {
    const j = normaliserTexte(brut);
    if (["tous", "chaque jour", "tous les jours"].includes(j)) JOURS.forEach((x) => resultat.add(x));
    else if (["semaine", "en semaine", "lun-ven"].includes(j)) JOURS.slice(0, 5).forEach((x) => resultat.add(x));
    else if (["weekend", "week-end", "we"].includes(j)) ["sam", "dim"].forEach((x) => resultat.add(x));
    else {
      const code = JOURS.find((x) => j.startsWith(x) || j === NOMS_JOURS[x]);
      if (code) resultat.add(code);
    }
  }
  return JOURS.filter((j) => resultat.has(j));
}

// L'heure d'un horaire ou d'une exception. Absente, vide ou « null » : erreur (jamais
// « pas d'épisode » par défaut). Gemini la range parfois dans « valeur » : on l'y reprend.
export function heureDemandee(op) {
  for (const brut of [op.heure, op.valeur]) {
    if (brut === undefined || brut === null) continue;
    const t = normaliserTexte(brut);
    if (t === "" || t === "null" || t === "undefined") continue;
    return heureValide(brut);
  }
  throw new Error("je n'ai pas compris l'heure (dis par exemple « 6 h 30 », ou « aucun » pour ne pas avoir d'épisode)");
}

// ─────────────── questions après une création (champs à préciser) ───────────────
export function nettoyerQuestions(liste) {
  return (Array.isArray(liste) ? liste : []).map((q) => String(q || "").replace(/\s+/g, " ").trim().slice(0, 160)).filter(Boolean).slice(0, 3);
}

// Quand Gemini n'en pose pas : les champs utiles restés vides, d'après ce qui a été dit (« dit »).
export function questionsParDefaut(regle, dit = {}) {
  const q = [];
  const fiche = regle.recherche?.fiche || {};
  const sortie = regle.modele === "sortie" || (regle.periode.type === "ponctuelle" && regle.recherche?.rendu !== "point");
  if (sortie) {
    if (!rempli(fiche.ou)) q.push("Où, ou dans quel rayon ?");
    if (!rempli(fiche.quand)) q.push("Pour quand ?");
    if (!rempli(fiche.avec_qui)) q.push("Avec qui (et quels âges) ?");
    if (!rempli(fiche.budget?.max)) q.push("Un budget maximum ?");
    if (!fiche.transport || fiche.transport === "aucun") q.push("Comment tu te déplaces ?");
  } else if (regle.periode.type === "ponctuelle") {
    q.push("Un angle, une région ou un pays à privilégier ?");
    if (!(typeof dit.minutes === "number" && dit.minutes > 0)) q.push(`Une autre durée que ${regle.recherche?.minutes || 3} minutes ?`);
  } else {
    if (regle.periode.type === "toujours" && !(Array.isArray(dit.jours) && dit.jours.length)) q.push("Tous les jours, ou certains jours seulement ?");
    if (regle.rubrique && !rempli(dit.place) && !rempli(dit.longueur)) q.push("À quel moment de l'épisode, et quelle longueur ?");
    if (!(Array.isArray(dit.sources) && dit.sources.length)) q.push("Une source particulière (site, flux, agenda) ?");
  }
  return q.slice(0, 3);
}

// Applique les opérations ; renvoie les changements lisibles, les actions à mener, et ce qui
// est lourd (à confirmer avant d'enregistrer). Les suppressions passent en dernier, de la plus
// grande à la plus petite, pour que les numéros cités par Gemini restent les bons.
export function appliquerOperations(config, operations, ctx) {
  const changements = [], actions = [], erreurs = [], reglesCreees = [], lourds = [], suppressions = [], dits = [], precisees = [];
  const liste = garderPonctuel(config, versRecherche(Array.isArray(operations) ? operations.filter((op) => op && typeof op === "object") : [], ctx.message));
  const numero = (op) => Number(/(\d+)/.exec(String(op.id || ""))?.[1] || 0);
  const ordonnees = [...liste.filter((op) => op.action !== "supprimer_regle"),
                     ...liste.filter((op) => op.action === "supprimer_regle").sort((a, b) => numero(b) - numero(a))];
  for (const op of ordonnees) {
    try {
      const resultat = appliquerUne(config, op, ctx);
      if (resultat?.changement) changements.push(resultat.changement);
      if (resultat?.action) actions.push(resultat.action);
      if (resultat?.regle) reglesCreees.push(resultat.regle);
      if (resultat?.dit) dits.push([resultat.regle, resultat.dit]);
      if (resultat?.precisee) precisees.push(resultat.precisee);
      if (resultat?.lourd) lourds.push(resultat.lourd);
      if (resultat?.suppression) suppressions.push(resultat.suppression);
    } catch (erreur) {
      erreurs.push(`${NOMS_ACTIONS[op.action] || op.action || "?"} : ${erreur.message}`);
    }
  }
  nettoyerPlanning(config.planning, ctx.aujourdHui);
  // Ce qui reste à préciser sur la (première) création : les questions de Gemini, sinon les champs vides utiles.
  const demandees = nettoyerQuestions(ctx.questions);
  const questions = dits.length ? (demandees.length ? demandees : questionsParDefaut(dits[0][0], dits[0][1])) : [];
  const creee = dits.length ? { id: dits[0][0].id, titre: dits[0][0].titre, recherche: dits[0][0].periode.type === "ponctuelle" } : null;
  return { changements, actions, erreurs, reglesCreees, lourds, suppressions, questions, creee, precisees };
}

// « Fais une nouvelle recherche sur… » : une recherche (onglet Recherches), pas une rubrique de
// l'épisode, même si Gemini en crée une. Seulement quand l'auditeur ne parle ni de rubrique, ni
// de son épisode, ni d'un rendez-vous qui revient.
const PARLE_RECHERCHE = /\brecherche\b|\bcherche[- ](?:moi|nous)\b|\btrouve[- ](?:moi|nous)\b/;
const PARLE_RUBRIQUE = /\brubrique|\bchronique|\bepisode|\bpodcast du (?:matin|jour)|\bmon podcast\b|\bchaque (?:jour|matin|semaine|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\b|\btous les (?:jours|matins|lundis|mardis|mercredis|jeudis|vendredis|samedis|dimanches)\b/;
export function versRecherche(operations, message) {
  const m = normaliserTexte(message || "");
  if (!PARLE_RECHERCHE.test(m) || PARLE_RUBRIQUE.test(m)) return operations;
  return operations.map((op) => op.action === "nouvelle_regle" && op.regle && typeof op.regle === "object" && op.regle.periode_type !== "ponctuelle"
    ? { ...op, regle: { ...op.regle, periode_type: "ponctuelle", place: undefined, longueur: undefined, jours: undefined, debut: undefined, fin: undefined } } : op);
}

// Un podcast ponctuel ne touche jamais l'épisode du jour. Quand une recherche ponctuelle est créée,
// on écarte ce que Gemini y ajoute parfois : nouvel épisode, relance de recherche (elle part
// d'elle-même), durée de l'épisode quotidien prise pour celle du podcast demandé. Un nouvel
// épisode demandé seulement pour des recherches ponctuelles devient leur recherche.
export function garderPonctuel(config, operations) {
  const ponctuelle = operations.some((op) => op.action === "nouvelle_regle" && op.regle?.periode_type === "ponctuelle");
  const ponctuelles = new Set(config.regles.filter((r) => r.periode.type === "ponctuelle").map((r) => r.id));
  const id = (x) => { const m = /(\d+)/.exec(String(x || "")); return m ? `R${Number(m[1])}` : ""; };
  return operations.flatMap((op) => {
    if (ponctuelle && (op.action === "nouvel_episode" || op.action === "resultats")) return [];
    if (ponctuelle && op.action === "regler" && op.chemin === "format.duree_minutes") return [];
    if (ponctuelle && op.action === "format_jour" && op.duree_minutes != null && !op.ton) return [];
    if (op.action === "nouvel_episode" && op.ids?.length && op.ids.every((x) => ponctuelles.has(id(x)))) {
      return [{ action: "resultats", ids: op.ids, format: "audio" }];
    }
    return [op];
  });
}

function appliquerUne(config, op, ctx) {
  switch (op.action) {
    case "regler": {
      if (!rempli(op.valeur) && typeof op.valeur !== "boolean") throw new Error("valeur manquante");
      // Une liste ne se remplace pas d'un bloc depuis une phrase (on perdrait le reste) : on ajoute.
      if (LISTES.includes(op.chemin)) {
        const elements = estListeConsignes(op.chemin) ? [op.valeur] : String(op.valeur).split(/[,;\n]/).filter((x) => x.trim());
        const faits = elements.map((valeur) => appliquerUne(config, { ...op, action: "ajouter_liste", valeur }, ctx).changement);
        return { changement: faits.join(" ; ") };
      }
      return { changement: regler(config, op.chemin, op.valeur) };
    }
    case "ajouter_liste":
    case "retirer_liste": {
      if (!LISTES.includes(op.chemin)) throw new Error("liste inconnue");
      const [section, cle] = op.chemin.includes(".") ? op.chemin.split(".") : [null, op.chemin];
      const conteneur = section ? config[section] : config;
      const actuelle = conteneur[cle];
      const valeur = String(op.valeur ?? "").trim();
      if (!valeur) throw new Error("élément vide");
      const nom = REGLAGES[op.chemin].nom;
      if (op.action === "retirer_liste") {
        // Le même élément, ou un élément qui le contient (« le sport » / « sport »).
        const v = normaliserTexte(valeur);
        let retires = actuelle.filter((x) => normaliserTexte(x) === v);
        if (!retires.length) retires = actuelle.filter((x) => normaliserTexte(x).includes(v) || v.includes(normaliserTexte(x)));
        if (!retires.length) throw new Error(`« ${valeur} » n'est pas dans la liste (${nom.toLowerCase()})`);
        conteneur[cle] = actuelle.filter((x) => !retires.includes(x));
        return { changement: `${nom} : − ${retires.join(", ")}` };
      }
      if (actuelle.length >= 20 && !actuelle.some((x) => normaliserTexte(x) === normaliserTexte(valeur))) {
        throw new Error("la liste est pleine (20 au plus) : retire d'abord un élément");
      }
      conteneur[cle] = nettoyerListe([...actuelle, valeur], 20, estListeConsignes(op.chemin) ? LONGUEUR_CONSIGNE : 80);
      if (PREFERES_DE[op.chemin]) {
        const preferes = PREFERES_DE[op.chemin];
        config.actus[preferes] = config.actus[preferes].filter((x) => normaliserTexte(x) !== normaliserTexte(valeur));
      }
      return { changement: `${nom} : + ${valeur}` };
    }
    case "horaire": {
      const jours = joursDepuisTexte(op.jours?.length ? op.jours : ["tous"]);
      if (!jours.length) throw new Error("jours non reconnus");
      const heure = heureDemandee(op);
      const coupes = heure ? [] : jours.filter((j) => config.planning.jours[j]);
      for (const j of jours) config.planning.jours[j] = heure;
      const changement = `Horaire ${resumerJours(jours)} : ${heure ? heureParlee(heure) : "pas d'épisode"}`;
      const plusAucun = JOURS.every((j) => !config.planning.jours[j]);
      return { changement, lourd: coupes.length >= JOURS_COUPES_LOURD || (coupes.length && plusAucun) ? changement : null };
    }
    case "exception": {
      const date = dateOuNull(op.date);
      if (!date || date < ctx.aujourdHui) throw new Error("date invalide");
      const heure = heureDemandee(op);
      config.planning.exceptions = config.planning.exceptions.filter((e) => e.date !== date);
      config.planning.exceptions.push({ date, heure });
      return { changement: `${dateCourte(date)} : ${heure ? heureParlee(heure) : "pas d'épisode"}` };
    }
    case "retirer_exception": {
      const date = dateOuNull(op.date);
      if (!date || !config.planning.exceptions.some((e) => e.date === date)) throw new Error("aucune exception ce jour-là");
      config.planning.exceptions = config.planning.exceptions.filter((e) => e.date !== date);
      return { changement: `Exception du ${dateCourte(date)} retirée` };
    }
    case "pause": {
      const du = dateOuNull(op.du), au = dateOuNull(op.au);
      if (!du || !au || au < du) throw new Error("dates de pause invalides");
      config.planning.pauses.push({ du, au });
      return { changement: `Pause du ${dateCourte(du)} au ${dateCourte(au)}` };
    }
    case "retirer_pause": {
      const du = dateOuNull(op.du);
      const pauses = config.planning.pauses.filter((p) => p.au >= ctx.aujourdHui);
      // Sans date : seulement s'il n'y a qu'une pause, sinon on ne devine pas laquelle.
      const visee = du ? pauses.find((p) => p.du === du) : pauses.length === 1 ? pauses[0] : null;
      if (!visee) throw new Error(pauses.length ? (du ? "aucune pause ne commence ce jour-là" : "précise laquelle (sa date de début)") : "aucune pause prévue");
      config.planning.pauses = config.planning.pauses.filter((p) => p !== visee);
      return { changement: `Pause du ${dateCourte(visee.du)} au ${dateCourte(visee.au)} retirée` };
    }
    case "approfondir": {
      const sujet = String(op.valeur ?? "").trim().slice(0, 80);
      if (!sujet) throw new Error("sujet vide");
      config.a_approfondir = [...config.a_approfondir.filter((a) => normaliserTexte(a.sujet) !== normaliserTexte(sujet)),
                              { sujet, demande_le: ctx.maintenantIso }].slice(-5);
      return { changement: `À creuser au prochain épisode : ${sujet}` };
    }
    case "nouvelle_regle": {
      const regle = nouvelleRubrique(config, op.regle || {}, ctx);
      const nom = regle.periode.type === "ponctuelle" ? "Recherche" : "Rubrique";
      const changement = `${nom} « ${regle.titre} » créée (${decrirePlace(config, regle)} ; ${sourcesEnMots(config, regle)})`;
      // Une recherche ponctuelle part tout de suite, dans son format (point en audio, ou idées écrites).
      const action = regle.periode.type === "ponctuelle" ? { type: "resultats", ids: [regle.id], format: formatRecherche(regle) } : null;
      return { changement, regle, action, dit: op.regle || {} };
    }
    case "modifier_regle": {
      const id = identifiantRegle(op.id);
      const existante = config.regles.find((r) => r.id === id);
      if (!existante) throw new Error(`rubrique ${id} introuvable`);
      const f = formulaireDepuisRegle(existante, profilPays(config).devise);
      const avant = JSON.stringify(f);
      completerFormulaire(f, op.regle || {}, ctx.message);
      if (JSON.stringify(f) === avant) throw new Error(`je n'ai pas compris quoi changer dans ${id}`);
      // Une ancienne rubrique sans source : on lui en propose d'après son sujet (visibles dans sa fiche).
      if (!sourcesUtilisables(f.sources, config).length) {
        f.sources = sourcesAuto({ titre: f.titre, consigne: f.consigne, fiche: f.fiche, condition: f.condition && f.condition.texte ? f.condition : null }, config);
      }
      const nouvellePlace = existante.rubrique && f.place !== existante.rubrique.apres ? f.place : null;
      if (nouvellePlace && !config.deroule.some((el) => el.cle === nouvellePlace)) throw new Error(`place « ${nouvellePlace} » inconnue`);
      const regle = enregistrerRubrique(config, f, existante, ctx.aujourdHui);
      // La fiche garde la place d'une rubrique déjà placée : la déplacer, c'est la remettre ailleurs.
      if (nouvellePlace && regle.rubrique) {
        placerRubriqueApres(config, id, nouvellePlace);
        regle.rubrique.apres = nouvellePlace;
      }
      // La réponse aux questions posées à la création d'une recherche : on la relance, précisée.
      if (regle.periode.type === "ponctuelle") {
        const relance = ctx.aPreciser?.id === id ? { type: "resultats", ids: [id], format: formatRecherche(regle) } : null;
        return { changement: `Recherche « ${regle.titre} » précisée (${decrirePlace(config, regle)})`, regle, action: relance, precisee: id };
      }
      return { changement: `Rubrique « ${regle.titre} » modifiée (${decrirePlace(config, regle)})`, regle, precisee: id };
    }
    case "supprimer_regle": {
      const id = identifiantRegle(op.id);
      const regle = config.regles.find((r) => r.id === id);
      if (!regle) throw new Error(`rubrique ${id} introuvable`);
      const table = supprimerRegle(config, id);
      const changement = `Rubrique « ${regle.titre} » supprimée`;
      return { changement, lourd: changement, suppression: { table, id } };
    }
    case "pause_regle":
    case "reactiver_regle": {
      const id = identifiantRegle(op.id);
      const regle = config.regles.find((r) => r.id === id);
      if (!regle) throw new Error(`rubrique ${id} introuvable`);
      regle.etat = op.action === "pause_regle" ? "pause" : "active";
      regle.modifie_le = ctx.aujourdHui;
      // Comme dans l'application : un seul interrupteur, le passage suit.
      const passage = config.deroule.find((el) => el.cle === id);
      if (passage) passage.actif = regle.etat === "active";
      return { changement: `Rubrique « ${regle.titre} » ${regle.etat === "pause" ? "en pause" : "réactivée"}` };
    }
    case "deplacer_rubrique": {
      const cle = cleRubrique(config, op.rubrique), apres = op.apres === "debut" ? "debut" : cleRubrique(config, op.apres);
      placerRubriqueApres(config, cle, apres);
      // Comme dans l'application : chaque rubrique retient la place qu'on lui a donnée.
      config.deroule.forEach((el, i) => {
        const regle = config.regles.find((r) => r.id === el.cle);
        if (regle?.rubrique) regle.rubrique.apres = i > 0 ? config.deroule[i - 1].cle : "ouverture";
      });
      return { changement: `${nomRubrique(config, cle)} placée ${apres === "debut" ? "en premier" : `après ${nomRubrique(config, apres)}`}` };
    }
    case "activer_rubrique":
    case "desactiver_rubrique": {
      const cle = cleRubrique(config, op.rubrique);
      const element = config.deroule.find((r) => r.cle === cle);
      if (!element) throw new Error(`rubrique « ${op.rubrique} » absente du déroulé`);
      element.actif = op.action === "activer_rubrique";
      const regle = config.regles.find((r) => r.id === cle);
      if (regle) { regle.etat = element.actif ? "active" : "pause"; regle.modifie_le = ctx.aujourdHui; }
      return { changement: `${nomRubrique(config, cle)} ${element.actif ? "activée" : "désactivée"}` };
    }
    case "nommer_voix": {
      const voix = trouverVoix(config.voix, op.id);
      if (!voix) throw new Error(`voix inconnue : ${op.id || "?"}`);
      renommerVoix(config.voix, voix, op.valeur);
      return { changement: config.voix.noms[voix] ? `${voix} s'appelle ${config.voix.noms[voix]}` : `${voix} reprend son nom` };
    }
    case "activer_voix":
    case "desactiver_voix":
      return { changement: activerVoix(config.voix, String(op.id || ""), op.action === "activer_voix") };
    case "voix_jour": {
      const jours = joursDepuisTexte(op.jours || []);
      if (!jours.length) throw new Error("jours non reconnus");
      const changements = jours.map((j) => choisirVoixJour(config.voix, j, op.ids || []));
      if (config.voix.mode !== "jours") { config.voix.mode = "jours"; changements.unshift("Animateurs : selon le jour"); }
      return { changement: changements.join(" ; ") };
    }
    case "format_jour": {
      const jours = joursDepuisTexte(op.jours || []);
      if (!jours.length) throw new Error("jours non reconnus");
      if (op.duree_minutes == null && !op.ton) throw new Error("quelle durée ou quel ton ?");
      const changements = jours.map((j) => choisirFormatJour(config.format, j, { duree_minutes: op.duree_minutes, ton: op.ton }));
      if (config.format.mode !== "jours") { config.format.mode = "jours"; changements.unshift("Durée et ton : selon le jour"); }
      return { changement: changements.join(" ; ") };
    }
    case "ajouter_source": {
      const valeur = String(op.valeur ?? "").trim();
      if (!valeur) throw new Error("quelle source ?");
      return { action: { type: "ajouter_source", valeur } };
    }
    case "retirer_source": {
      // Les Actualités globales ne le lisent plus ; s'il ne sert à aucune rubrique, il quitte la liste.
      const nom = normaliserTexte(op.valeur);
      if (!nom) throw new Error("quelle source ?");
      const flux = fluxActus(config);
      const retires = flux.filter((f) => normaliserTexte(f.nom).includes(nom));
      if (!retires.length) throw new Error("source introuvable");
      if (retires.length === flux.length) throw new Error("garde au moins une source");
      const ids = new Set(retires.map((f) => f.id));
      const servis = new Set(config.regles.flatMap((r) => r.recherche?.sources || []));
      config.actus.flux_lus = config.actus.flux_lus.filter((id) => !ids.has(id));
      config.sources.flux = config.sources.flux.filter((f) => !ids.has(f.id) || servis.has(`flux:${f.id}`));
      return { changement: `Source retirée : ${retires.map((f) => f.nom).join(", ")}` };
    }
    case "nouvel_episode":
      return { action: { type: "nouvel_episode", ids: (op.ids || []).map(identifiantRegle) } };
    case "resultats":
      return { action: { type: "resultats", ids: (op.ids || []).map(identifiantRegle), format: op.format === "audio" ? "audio" : "ecrit" } };
    case "assistant":
      return { action: { type: "assistant", valeur: op.valeur || ctx.message } };
    case "afficher":
      return { action: { type: "afficher", valeur: String(op.valeur || "reglages") } };
    case "annuler":
      return { action: { type: "annuler" } };
    default:
      return null;
  }
}

function identifiantRegle(id) {
  const m = /(\d+)/.exec(String(id || ""));
  if (!m) throw new Error("numéro de rubrique manquant");
  return `R${Number(m[1])}`;
}

function cleRubrique(config, valeur) {
  const v = normaliserTexte(valeur);
  if (!v) throw new Error("quelle rubrique ?");
  if (/^r\d+$/.test(v)) return v.toUpperCase();
  const cle = Object.keys(RUBRIQUES).find((k) => k === v || normaliserTexte(RUBRIQUES[k]).startsWith(v));
  if (cle) return cle;
  const regle = config.regles.find((r) => normaliserTexte(r.rubrique?.titre || r.titre).includes(v));
  if (regle) return regle.id;
  throw new Error(`rubrique « ${valeur} » introuvable`);
}

export function resumerJours(jours) {
  const cle = jours.join(",");
  if (cle === JOURS.join(",")) return "tous les jours";
  if (cle === JOURS.slice(0, 5).join(",")) return "du lundi au vendredi";
  if (cle === "sam,dim") return "le week-end";
  return jours.map((j) => NOMS_JOURS[j]).join(", ");
}

// ─────────────────────────── ce qu'on montre ───────────────────────────────

// Le message pour l'auditeur, montré dans l'application. La phrase de
// Gemini n'est gardée que si elle ne risque pas de contredire ce qui a été fait : elle
// accompagne des changements réussis, ou répond quand il n'y a rien à changer.
export function messageCompris(resultat) {
  const { changements = [], erreurs = [], a_confirmer: aConfirmer = [], reponse = "", suites = [], questions = [] } = resultat;
  const note = String(reponse || "").trim();
  if (aConfirmer.length) {
    return { titre: "À confirmer avant que je l'applique :", lignes: aConfirmer, erreurs, note: "", confirmer: true };
  }
  if (changements.length) return { titre: "C'est fait :", lignes: [...changements, ...suites], erreurs, note: erreurs.length ? "" : note,
    questions: nettoyerQuestions(questions) };
  if (erreurs.length) return { titre: "Je n'ai rien changé.", lignes: suites, erreurs, note: "" };
  return { titre: "", lignes: suites, erreurs, note: note || (suites.length ? "" : "Je n'ai rien changé.") };
}
