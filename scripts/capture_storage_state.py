from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright


LOGIN_URL = "https://www.expireddomains.net/login/"


def main() -> int:
    output_path = Path(__file__).resolve().parent.parent / "storage_state.json"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(LOGIN_URL)

        print("")
        print("Connecte-toi manuellement sur ExpiredDomains.net.")
        print("Coche 'Remember Me'.")
        print("Passe le code email si demande.")
        print("Une fois redirige vers l'espace membre, reviens ici et appuie sur Entree.")
        input()

        context.storage_state(path=str(output_path))
        browser.close()

    print(f"storage_state.json saved to: {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
