# FR Domain Watcher

Détecte automatiquement les noms de domaine .fr libres chaque jour avec un historique web.

## Pipeline

```
Toutes les 2h :
  ├─ Dernier run complet < 12h ? → stop
  ├─ Hash AFNIC identique ? → stop
  └─ Hash différent → pipeline :
       ├─ 1. Diff AFNIC → drops du jour
       ├─ 2. Filtre DNS (répond = on écarte)
       ├─ 3. Filtre WHOIS (registrar présent = on écarte)
       ├─ 4. Filtre Wayback (pas d'historique = on écarte)
       └─ 5. Mail avec fichier domaines-dd-mm-yy.xlsx en pièce jointe
```

## Structure des fichiers à créer dans ton repo

```
ton-repo/
├── .github/
│   └── workflows/
│       └── main.yml          ← le workflow GitHub Actions
├── scripts/
│   └── check_domains.py      ← le pipeline complet
├── data/
│   ├── last_hash.txt         ← laisser vide
│   ├── last_run.txt          ← laisser vide
│   └── previous_domains.txt  ← laisser vide
└── README.md
```

## Installation

### 1. Créer le repo GitHub

- Crée un repo **privé** sur GitHub
- Reproduis exactement la structure ci-dessus
- Les fichiers dans `data/` doivent exister mais être vides

### 2. Configurer les Secrets GitHub

Dans ton repo → **Settings → Secrets and variables → Actions → New repository secret**

| Nom | Valeur |
|-----|--------|
| `GMAIL_ADDRESS` | Ton adresse Gmail d'envoi |
| `GMAIL_APP_PASSWORD` | Mot de passe d'application Gmail (voir ci-dessous) |
| `RECIPIENT_EMAIL` | L'adresse qui reçoit les alertes |

### 3. Créer un mot de passe d'application Gmail

1. Va sur [myaccount.google.com](https://myaccount.google.com)
2. Sécurité → Validation en deux étapes (doit être activée)
3. Sécurité → Mots de passe des applications
4. Crée un mot de passe pour "Mail"
5. Copie le code généré (16 caractères) → c'est ton `GMAIL_APP_PASSWORD`

### 4. Activer GitHub Actions

- Va dans l'onglet **Actions** de ton repo
- Clique sur **"I understand my workflows, go ahead and enable them"**

### 5. Premier run

Le premier run initialise `previous_domains.txt` sans envoyer de mail.
À partir du deuxième run, le diff fonctionne normalement.

Tu peux déclencher un run manuel via **Actions → FR Domain Watcher → Run workflow**.

## Ce que tu reçois par mail

Un fichier `domaines-dd-mm-yy.xlsx` en pièce jointe avec :
- La liste des domaines .fr libres du jour
- La date de détection

## 100% gratuit

- AFNIC OpenData : gratuit
- DNS check : gratuit (python dnspython)
- WHOIS : gratuit (python-whois)
- Wayback Machine : gratuit
- GitHub Actions : gratuit
- Gmail SMTP : gratuit