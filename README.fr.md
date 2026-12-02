# voxcheck

**Votre voix off dit-elle vraiment votre script ?**

Vous avez généré une voix de synthèse, vous l'avez coupée, mixée, puis rendue dans la vidéo.
Quelque part, une phrase a été tronquée, une réplique a sauté, ou une phrase parasite s'est glissée.
`voxcheck` écoute le fichier final et dit, réplique par réplique, ce qui s'y trouve vraiment.

- Tourne **en local** avec Whisper (le modèle est téléchargé une fois, au premier lancement). Pas de compte, pas de clé.
- Marche sur une vidéo ou un fichier son, dans les langues écrites avec des espaces entre les mots (voir Limites).
- Rend un **code de sortie** à placer devant l'étape « publier ».

[English version](README.md)

```
$ voxcheck final.mp4 script.txt
...
OK  001     0.0-   1.4 s  100%  heard: bienvenue sur la chaine
!!  002     2.4-   3.4 s   25%  heard: aujourd hui on
OK  003     4.9-   6.4 s  100%  heard: il vous faut une seule cle plate
??  extra speech     6.9-  10.0 s  not in the script: pensez a vous abonner et a activer la cloche

2/3 lines found at 70% or more; listen again: 002; extra speech: 1
```

## Installer

```
pip install "voxcheck[whisper] @ git+https://github.com/realaudreyserber-afk/voxcheck"
```

ou, depuis une copie de ce dossier :

```
pip install ".[whisper]"
```

`[whisper]` installe faster-whisper, le moteur par défaut. Pour `--engine whisper`, ajoutez `pip install openai-whisper`.
Il faut aussi [ffmpeg](https://ffmpeg.org/) dans le PATH.

Le premier lancement télécharge le modèle Whisper : quelques centaines de Mo pour `small`, plus de 1 Go pour
`medium` (depuis Hugging Face pour faster-whisper, depuis OpenAI pour openai-whisper). Les lancements suivants
le lisent sur le disque et n'ont pas besoin du réseau. `--model` accepte aussi le dossier d'un modèle
faster-whisper que vous avez déjà.

Pour utiliser une carte NVIDIA, ajoutez `pip install nvidia-cublas-cu12 nvidia-cudnn-cu12`. Si la carte
n'est pas utilisable, voxcheck le dit et continue sur le processeur ; avec `--device cuda`, il s'arrête sur une
erreur à la place.
`voxcheck.py` est un fichier unique : on peut aussi le copier et lancer `python voxcheck.py` (ajoutez
`pip install num2words` pour comparer les nombres écrits en chiffres aux nombres dits en lettres).

## Utiliser

```
voxcheck MEDIA SCRIPT [options]
```

Le script peut être :

| Fichier | Contenu | Mode |
|---|---|---|
| `.txt` (ou `.md`, `.text`, sans extension) | une réplique par ligne ; une ligne qui commence par `#` est un commentaire | les répliques sont alignées, dans l'ordre, sur tout le son |
| `.srt` `.vtt` | sous-titres ; chaque réplique garde comme identifiant le numéro du sous-titre (ou son identifiant WebVTT) | chaque réplique est cherchée autour de son instant |
| `.json` | `[{"id", "text", "start", "end"}]` ou `{"lines": [...]}` (`duration` peut remplacer `end`) | minuté seulement si chaque réplique a `start` et `end` (ou `duration`), en secondes |

- Une phrase par ligne attrape plus qu'un paragraphe par ligne (voir Limites).
- `#` ne compte qu'en début de ligne : il n'y a pas de commentaire en fin de ligne.
- Dans tous les formats, les indications entre crochets (`[pause]`, `[Music]`) et les `<balises>` ne sont pas
  dites et sont ignorées ; une réplique faite seulement de cela est sautée.
- Un script `.json` dont certaines répliques n'ont pas `start` et `end` (ou `duration`) est contrôlé sans
  minutage, dans l'ordre, et une note le dit. Une note dit aussi quand des répliques minutées commencent après le
  dernier mot entendu : le son est peut-être coupé, ou les temps ne sont pas en secondes.
- Les temps des sous-titres peuvent avoir des millisecondes ou non, les entités HTML (`&amp;`) sont décodées, et
  un sous-titre qui finit avant de commencer est une erreur.
- Les fichiers sont lus en UTF-8, ou en UTF-16 avec une marque d'ordre des octets (ce qu'écrit `>` dans Windows
  PowerShell 5.1). Toute autre extension de script (`.ass`, `.docx`...) est refusée.

Options utiles :

| Option | Effet |
|---|---|
| `--lang fr` | langue parlée (`fr-BE`, `pt-BR`... pour les nombres régionaux). Par défaut : détectée par Whisper |
| `--model small` | modèle Whisper, ou dossier d'un modèle faster-whisper. `small` convient sur un processeur |
| `--engine whisper` | `auto` (par défaut), `faster-whisper` ou `whisper` (openai-whisper) |
| `--device cuda` | `auto` (par défaut), `cpu` ou `cuda` |
| `--threshold 0.7` | part des mots d'une réplique qui doit être entendue (entre 0 et 1) |
| `--margin 1.5` | tolérance en secondes autour d'une réplique minutée |
| `--json rapport.json` | écrit le rapport complet, voir plus bas |
| `--transcript mots.json` | saute Whisper et prend votre propre transcription mot par mot, voir plus bas |
| `--no-cache` | transcrire de nouveau, sans lire ni écrire le cache |
| `--no-second-pass` | ne pas réécouter les répliques désignées |
| `--mutation` | auto-test, voir plus bas |
| `--second-ear gemini` | second avis par un modèle multimodal, voir plus bas |
| `--strict` | avec `--second-ear` : les défauts qu'elle compte donnent aussi le code 3 (seule, l'option est ignorée, avec une note) |

Codes de sortie : `0` tout est retrouvé, `3` au moins une réplique à réécouter, `1` erreur (y compris une seconde
passe ou une seconde écoute qui échoue), `2` ligne de commande invalide (option inconnue, `--threshold 0,7`...).
Avec `--mutation`, voir plus bas.

```
voxcheck final.mp4 script.txt && ./publish.sh
```

Le pourcentage affiché est arrondi vers le bas : avec un seuil en pourcentage entier (`0.7`, `0.85`...), une
réplique sous le seuil n'affiche jamais le seuil lui-même.

Essayer sans installer Whisper, depuis une copie de ce dossier (`git clone https://github.com/realaudreyserber-afk/voxcheck`,
puis `cd voxcheck`) :

```
python voxcheck.py final.mp4 examples/script.txt --transcript examples/transcript-cut.json
```

Avec `--transcript`, le média n'est pas lu et n'a pas besoin d'exister. Cette commande rend le code 3 : la
réplique 002 est coupée et une phrase a été ajoutée. `examples/transcript-good.json` rend 0.

### Votre propre transcription

`--transcript` prend `{"words": [{"word", "start", "end"}, ...]}` (temps en secondes), la même liste seule, ou
le JSON qu'écrit `whisper --word_timestamps True`. Le média n'est alors lu que par `--second-ear`, et il n'y a
pas de seconde passe.

### Le rapport JSON

`--json` écrit chaque réplique (`id`, `text`, `start`, `end`, `share`, `ok`, `heard`, et `second_pass` :
réécoutée), les paroles en trop (`extra`), les répliques à réécouter (`relisten`) et les réglages (`threshold`,
`margin`, `language`, `version`, `transcript`). `ok` est le verdict du seul contrôle réplique par réplique ;
`exit_code` est le verdict final, après `--mutation`, `--strict` et les erreurs. `second_ear` porte ce que la
seconde écoute a signalé, `mutation` la réplique remplacée et si elle a été attrapée. Quand la seconde passe ou
la seconde écoute échoue, `second_pass` ou `second_ear`, en tête du rapport, porte son `error`. `share` est
arrondi vers le bas à trois décimales. Le rapport est vérifié avant la transcription : il n'écrase jamais un
fichier d'entrée, et son dossier est créé.

### Cache

Les transcriptions sont gardées dans le dossier `voxcheck` de `VOXCHECK_CACHE`, sinon de `XDG_CACHE_HOME`,
sinon de `~/.cache` ; supprimez ce dossier pour vider le cache. La clé tient compte de la date et de la taille du
fichier : une vidéo rendue de nouveau sous le même nom est transcrite de nouveau. Seule la première transcription
est gardée, jamais celle réparée par la seconde passe : la même commande rend donc le même verdict.
`--no-cache` ne le lit ni ne l'écrit.

### Variables d'environnement

| Variable | Effet |
|---|---|
| `VOXCHECK_CACHE` | emplacement du cache, voir plus haut |
| `GEMINI_API_KEY` (ou `GOOGLE_API_KEY`) | clé pour `--second-ear gemini` |
| `VOXCHECK_GEMINI_MODEL` | modèle Gemini essayé en premier, avant `gemini-flash-latest` et `gemini-2.5-flash` |
| `VOXCHECK_DEBUG` | toute valeur autre que vide, `0`, `false` ou `no` affiche la pile d'appels Python d'une erreur |

## Ce qu'il attrape

| Problème | Ce qu'on voit |
|---|---|
| une réplique manque | `!!` à 0 %, sauf si une voisine dit ses mots (voir Limites) |
| une réplique est coupée de plus de 30 % de ses mots (`--threshold 0.7` par défaut) | `!!` avec la partie entendue |
| une réplique dite au mauvais moment (script minuté) | `!!` à l'instant prévu |
| une phrase ajoutée au script, ou une réplique dite deux fois (4 mots ou plus une fois les nombres écrits en lettres, sur une seconde ou plus) | `??  extra speech` |

Une réplique passe dès 70 % de ses mots : une coupure plus courte (le dernier mot ou les deux derniers d'une
longue réplique), ou une phrase absente ou remplacée dans un paragraphe, sort `OK`. Une phrase dite à la place
d'une phrase du script n'est pas une parole en trop : elle baisse seulement le score de sa réplique. Voir
Limites.

Les nombres sont comparés en lettres : `120` dans le script correspond à « cent vingt » dans le son
(grâce à [num2words](https://pypi.org/project/num2words/), pour les langues qu'il connaît ; `--lang fr-BE` donne
« septante »). `$120` et `120 €` sont lus « 120 dollars » et « 120 euros », `$2 million` « 2 million
dollars ». `%` est lu en mots en anglais, français, espagnol, italien, portugais et allemand (« percent »,
« pour cent »...), et ignoré dans les autres langues. Un nombre collé à une unité ou à une heure (`250g`,
`21h30`) donne les mêmes mots que `250 g`, `21 h 30`. Avec num2words, les ordinaux abrégés (`1st`, `2nd`,
`1er`, `2e`) sont écrits en lettres en anglais et en français.
Un mot ou deux, c'est pareil : « can not » vaut « cannot », « battle-field » vaut « battlefield » ; `œ` et `oe`
aussi.

La reconnaissance vocale écrit les noms à sa façon (un nom comme « Vellmora di Quessa » peut revenir
« velmora dikessa ») et se trompe d'homophone. Là où des mots du script manquent, ce qui a été entendu à leur
place est comparé lettre par lettre, et compte en partie quand les lettres se ressemblent à 70 % ou plus. Cette
ressemblance porte sur l'orthographe, pas sur le sens : « thirty » entendu pour « thirteen » compte aussi en
partie. Et dans un script en texte seul, quand les mots bien entendus d'une réplique courte sont isolés, sans
autre mot bien entendu à côté d'eux (un script d'une seule réplique, par exemple), toute la réplique est
comparée ainsi. Si ses lettres se ressemblent encore à 70 % ou plus, même un mot qui s'écrit très différemment,
un nombre faux compris, partage le crédit des mots qui l'entourent : « Absolutely 2 wonderful. » entendu
« absolutely seven wonderful » passe à 82 % (voir Limites). Sinon, toute la réplique, mots bien entendus compris,
sort à 0 % sans rien d'entendu, comme si elle manquait : « Use 2 screws. » entendu « use seven screws ». Une
réplique minutée garde le crédit des mots bien entendus : les deux y donnent 66 %. Un trou de plus de 40 mots ne
compte pas.

## Seconde passe

Sur un fichier long, Whisper saute parfois plusieurs secondes de parole, surtout sur de la musique :
la réplique est là, mais la transcription a un trou. Chaque réplique désignée est donc transcrite une seconde
fois avant le verdict, sur un passage qui va de la réplique retrouvée avant elle à la réplique retrouvée après
elle (pour une réplique minutée : son propre instant, plus la marge et 2 s de chaque côté). Une réplique
retrouvée ainsi s'affiche `ok` en minuscules.

Sur un vrai tutoriel de 5 min 50 avec musique de fond, la première passe avait manqué 20 secondes de
parole et désigné 2 répliques sur 24. La seconde passe (25 secondes de son) a retrouvé les deux.

Un passage réécouté couvre aussi les répliques voisines qui étaient bonnes, et la réécoute peut en perdre une.
Un passage n'est donc gardé que si toutes les répliques retrouvées avant le sont encore après.

Dans un script en texte seul, quand aucune réplique n'est retrouvée autour des répliques désignées (un rendu
muet, le mauvais script), leur passage serait le fichier entier, déjà entendu par la première passe : il est
sauté, et la sortie le dit. Dans un script minuté, chaque réplique désignée garde son propre passage (son instant
± marge + 2 s), sauté seulement si ces passages, mis bout à bout, couvrent tout le fichier : sur un rendu muet avec
une intro ou un générique, la seconde passe peut durer presque autant que la première. Il n'y a pas de seconde
passe avec `--transcript` ni avec
`--no-second-pass`. Si la seconde passe échoue (mémoire pleine, par exemple), le verdict de la première passe est
affiché et écrit, et le code de sortie est 1.

## Il désigne, il ne juge pas

Un `!!` veut dire « écoutez ici », pas « c'est cassé ». La reconnaissance vocale confond les
homophones et les noms propres, ce qui baisse un score sans défaut réel. Écoutez avant de corriger.

L'inverse est vrai aussi, donc l'outil peut prouver qu'il sait échouer :

```
$ voxcheck final.mp4 script.txt --mutation
MUTATION: line 002 replaced by a foreign sentence (it must come out as '!!')
...
mutation caught: the check can fail.
this run does not judge the file: run it again without --mutation for the verdict
```

`--mutation` remplace une réplique du script par une phrase sans rapport : la deuxième, ou la première réplique
retrouvée si la deuxième ne l'est pas. Si cette réplique sort quand même en `OK`, le contrôle ne marche pas sur
ce fichier et ses feux verts ne valent rien. Ce lancement ne juge pas le fichier : le code `0` veut dire que la
mutation a été attrapée, `1` qu'elle ne l'a pas été, qu'aucune réplique n'est retrouvée même sans elle
(« mutation inconclusive »), ou une erreur.

Les phrases en trop (`??`) sont signalées mais ne changent pas le code de sortie.

## Seconde écoute (facultatif)

Whisper entend des mots. Il n'entend pas une musique qui couvre la voix, une voix qui change, un bruit.
`--second-ear gemini` envoie le son (10 minutes au plus) et les 12 000 premiers caractères du script à Gemini,
et affiche les défauts entendus. Il faut une variable d'environnement `GEMINI_API_KEY` (ou `GOOGLE_API_KEY`),
vérifiée avant la transcription, et le son comme le texte du script quittent votre machine. Sur un fichier de
plus de 10 minutes, elle ne reçoit que les répliques dites dans les 10 premières.

C'est un second avis. Dans notre propre usage, le même modèle a rendu deux verdicts opposés sur le
même fichier (d'abord « son clair », puis « 18 défauts bloquants ») : les longs silences entre les
répliques étaient pris pour des coupures. C'est le contrôle réplique par réplique qui a tranché.
Voilà pourquoi les défauts qu'elle entend ne changent le code de sortie qu'avec `--strict` : alors un défaut
marqué bloquant, ou une répétition, une parole incompréhensible, une mauvaise prononciation, un écart au script,
un changement de voix ou une coupure non marqués mineurs (marqués `*` à l'écran) donnent 3.
Si la seconde écoute elle-même échoue (réseau, quota, réponse inutilisable), le code est 1, même sans
`--strict` ; le rapport réplique par réplique est gardé, et `--json` note l'erreur. Sans clé, elle s'arrête tout
de suite, aussi avec 1. La clé n'apparaît jamais dans un message.

## Mesuré

Le 28/11/2026, sous Windows 11, Python 3.13, faster-whisper 1.2.1, modèle `small`, processeur :

| Cas (voix de synthèse française, 3 répliques, 8 à 12 s) | Résultat |
|---|---|
| voix complète | 3/3, code 0 |
| deuxième réplique coupée après deux mots | réplique 002 à 25 %, code 3 |
| une phrase ajoutée entre deux répliques | 3/3 et une `extra speech` |
| `--mutation` | attrapée |
| fichier vidéo avec le `.srt` qui correspond | 3/3, code 0 |
| même vidéo, un sous-titre retardé de 13 s | cette réplique à 0 %, code 3 |
| vidéo sans piste son | erreur, code 1 |
| `--second-ear gemini` sur la voix coupée et sur la voix complète | défaut signalé / aucun |

Environ 13 secondes par fichier, chargement du modèle compris.

Vraies vidéos (narration française sur musique, script tiré de la timeline de production) :

| Cas | Résultat |
|---|---|
| teaser de 30 s, 6 répliques, minuté et texte seul | 6/6, code 0 |
| tutoriel de 5 min 50, 24 répliques, minuté | 22/24 après la première passe, 24/24 après la seconde, code 0 |
| même fichier, script en texte seul | 24/24 après la seconde passe, code 0 |
| tutoriel de 3 min 53, 19 répliques, minuté | 19/19, code 0 |
| tutoriel de 5 min 50 avec une réplique rendue muette exprès | cette réplique à 0 %, code 3 |
| `--mutation` sur le tutoriel de 5 min 50 | attrapée |

Environ 150 secondes pour 5 min 50 de son sur un processeur.

Anglais (deux voix de synthèse sur un fond musical, 16 répliques, 90 s, deux passages de 9 secondes de musique seule) :

| Cas | Résultat |
|---|---|
| voix d'homme, script en texte seul, puis script minuté | 16/16, code 0 |
| voix de femme, script en texte seul | 16/16, code 0 |
| une réplique retirée, texte seul, puis minuté | cette réplique à 0 %, code 3 |
| `--mutation` | attrapée |

Le script disait « 2 hours », « 24 deck screws », « 120 dollars » ; la transcription disait
« two hours », « twenty four », « $120 ». Les trois ont été reconnus.

Voix humaines enregistrées (quatre lecteurs bénévoles différents du même discours du domaine public, sur
[LibriVox](https://librivox.org/), de 1 min 55 à 2 min 41, 10 répliques, script en texte seul) :

| Cas | Résultat |
|---|---|
| lecteurs 1, 2, 3 et 4 | 10/10 chacun, code 0 |
| l'annonce et le générique de fin dits par les lecteurs | signalés en `extra speech` |
| une phrase rendue muette exprès | cette réplique à 0 %, code 3 |
| `--mutation` | attrapée |

Environ 75 secondes par enregistrement.

Voix humaine sur musique (lecteur 4 mélangé à un fond musical à trois niveaux : 11 dB sous la voix,
2 dB sous la voix, et 6 dB au-dessus) :

| Cas | Résultat |
|---|---|
| musique douce, forte et très forte | 10/10 chacune, code 0 |
| musique forte, une phrase rendue muette exprès | cette réplique à 0 %, code 3 |
| `--mutation` | attrapée |

Sur carte graphique (RTX 2080 Ti, `--device cuda`) :

| Cas | Résultat | Durée |
|---|---|---|
| tutoriel de 5 min 50, 24 répliques | 24/24 après la seconde passe, code 0 | 23 s (150 s sur processeur) |
| le même, une réplique rendue muette exprès | cette réplique à 0 %, code 3 | 21 s |
| voix humaine sur musique très forte | 10/10, code 0 | 12 s |
| bibliothèques de la carte absentes, réglage par défaut | message affiché, continue sur le processeur | |
| bibliothèques de la carte absentes, `--device cuda` | erreur claire, code 1 | |

Vidéos longues (narration française, script en texte seul d'environ 3 000 mots avec des `[pause]`, sur carte graphique) :

| Cas | Résultat | Durée |
|---|---|---|
| épisode d'environ 20 min, 83 paragraphes, modèle `small` | 82/83, code 3 | 100 s |
| le même, modèle `medium` | 83/83, code 0 | 158 s |
| le même, un paragraphe rendu muet exprès | ce paragraphe à 0 %, code 3 | 94 s |
| le même, `--mutation` | attrapée | |
| épisode d'environ 23 min, 93 paragraphes, modèle `small` | 93/93, code 0 | 159 s |

Avec le moteur d'origine (`--engine whisper`, openai-whisper 20250625, processeur) : voix de synthèse
complète et coupée, teaser de 30 s, vidéo anglaise de 90 s avec une réplique retirée, lecteur humain, tutoriel
de 5 min 50 (24/24 en 143 s) et `--mutation` ont tous rendu les mêmes verdicts que faster-whisper.

Le seul paragraphe désigné par `small` est en anglais, au milieu de la narration française. Il est bien dit ;
`small` ne sait pas l'écrire, `medium` si.

Le 02/12/2026, après une relecture du code, 24 de ces cas ont été repassés avec cette version et avec celle
d'avant la relecture (carte graphique, un cache de transcriptions neuf pour chacune) : mêmes codes de sortie,
mêmes répliques désignées. Deux changements visibles : un paragraphe de l'épisode de 20 minutes passe de 90,9 % à
100 % (« 18ème » est maintenant lu « dix-huitième »), et les répliques d'un sous-titre portent maintenant leur
propre numéro (« 3 » au lieu de « 003 »). `--engine whisper` et `--second-ear gemini` ont rendu de nouveau les
mêmes verdicts sur la voix de synthèse, complète et coupée.

Les tests unitaires
(`python -m unittest discover -s tests`) n'ont besoin ni de Whisper ni de ffmpeg. Sans num2words, les tests qui
en ont besoin sont sautés.

## Limites

- Mesuré sur du son français (voix de synthèse, vraies productions) et anglais (voix de synthèse sur musique,
  lecteurs humains enregistrés), jusqu'à environ 23 minutes. Les autres langues devraient marcher, sans mesure.
- Les langues écrites sans espace entre les mots (chinois, japonais, thaï) ne sont pas gérées.
- Le mode sans minutage attend les répliques dans l'ordre où elles sont dites.
- Une réplique passe dès 70 % de ses mots (`--threshold`) : ses derniers mots peuvent être coupés, ou une phrase
  peut manquer ou être remplacée dans un paragraphe, et elle sort quand même `OK`. Une phrase par ligne attrape
  une phrase absente (0 %), pas un dernier mot coupé. Un `--threshold` plus haut en attrape davantage, au prix de
  plus de fausses alertes sur les noms et les homophones.
- Une réplique courte a un score grossier. Un mot mal entendu peut la faire tomber à 50 %, ou la laisser passer
  quel que soit le sens, puisque ce sont les lettres qui sont comparées (voir Ce qu'il attrape). Avec
  `--lang en`, « Hello there » entendu « hello where » donne 90 %, « Use 2 screws. » entendu « use three
  screws » 76 %, et « It costs 13 euros. » entendu « it costs thirty euros » 91 %.
- Une réplique jamais dite peut passer grâce aux mots de ses voisines. Dans un script minuté, une réplique est
  créditée de tous les mots entendus dans la marge `--margin` autour de son instant, ceux de ses voisines
  compris, et passe si 70 % de ses mots y sont dits : « Merci. » écrit juste avant « Merci d'être là », ou
  « Et 250g de sucre. » écrit juste après « ... il faut 250g de farine. » (avec num2words, un nombre compte pour
  les mots qui l'écrivent : « 250g » fait quatre mots, « deux cent cinquante g »). `--margin 0.4` l'évite pour
  une réplique de plusieurs mots, si les temps collent au son. Une réplique d'un mot est créditée dès que la
  voisine qui le dit commence moins de 0,3 s environ après elle (un mot entendu compte quand son milieu tombe dans
  la marge) : avec des sous-titres posés bout à bout, « Thanks. » passait encore avec des temps exacts et
  `--margin 0.4` ou `0.2` dans notre essai, et n'était attrapée qu'avec `--margin 0.1` ou moins, ce qui ne laisse
  aucune place à des temps un peu décalés. Une réplique de deux mots ne l'est que si la voisine commence juste à
  sa fin et dit vite ses deux premiers mots : « Thank you. » jamais dite, juste avant « Thank you for coming »,
  était attrapée à 50 % même avec des sous-titres bout à bout, pour des mots de 0,3 s toutes les 0,4 s. Dans un
  script en texte seul aussi, une réplique courte dont les mots ouvrent la réplique suivante (« Merci. » juste
  avant « Merci d'être là ») peut en être créditée et passer. Écoutez vous-même les répliques courtes dont les
  mots ouvrent la suivante.
- Une parole en trop de 3 mots ou moins (« Abonnez-vous ! »), ou de moins d'une seconde, n'est pas signalée, pas
  plus qu'une réplique de 3 mots ou moins dite deux fois. Les mots se comptent une fois les nombres écrits en
  lettres : avec num2words, « buy 120 now » dit en anglais fait 6 mots (« buy one hundred and twenty now ») et
  est signalé.
- Dans un script `.txt`, une réplique parlée qui commence par `#` (« #1 astuce... ») est prise pour un
  commentaire et sautée, même après une espace ; une note dit combien de lignes ont été sautées (comparez ce
  compte aux commentaires que vous avez écrits) et en cite une, d'abord une ligne où `#` touche un mot ou un
  nombre. Écrivez-la autrement (« Astuce 1... »), ou passez par un script `.json` ou `.srt`.
- La seconde passe fait confiance aux répliques retrouvées à la première. Quand deux répliques voisines se
  ressemblent beaucoup, la réplique désignée peut être la voisine de celle qui manque vraiment : écoutez aussi ses
  voisines.
- Les unités et les abréviations sont comparées telles qu'écrites : « h » et « heures », « g » et « grammes »,
  « kg » et « kilograms », « May 1 » et « May first » sont des mots différents. Le 02/12/2026 (voix de synthèse,
  modèle `small`, script écrit tout en lettres), Whisper a écrit « 21h30 », « 50 % », « 1er mai », « 2e » ou
  « 2ème étage », « 250 g », « 5 km » et « 18h » en français, et « 5% », « May 1 » ou « May 1st », « 10 kg » et
  « 9.30 » en anglais. Toutes les répliques sont passées (7/7 et 5/5), mais celles qui ont une unité, ou
  « May 1 », ont perdu 15 à 25 %.
- Le premier lancement a besoin du réseau, pour télécharger le modèle Whisper. Ensuite, la copie sur le disque
  sert, sans aucun appel au réseau.
- La carte graphique n'a été mesurée que sous Windows. Si seule cuDNN manque, faster-whisper peut arrêter tout le
  processus au lieu de passer sur le processeur (non mesuré).
- Le minutage des mots par Whisper peut être faux près d'un long silence, et Whisper invente parfois quelques mots
  sur une fin silencieuse (une mention de sous-titrage, typiquement) ; `extra speech` reste indicatif pour ces raisons.
- Un passage dans une autre langue que la narration (titre étranger, citation) peut demander `--model medium`.
- Il contrôle les mots. Il ne dit rien du ton, du rythme ni de la qualité de prononciation.

## Licence

MIT
