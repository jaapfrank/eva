"""Dutch resident questions are classified before any private source is read."""

import pytest

from eva.adapters.local_tokenizer import native_text


@pytest.mark.parametrize(("text", "key", "only"), [
    ("Wat is onze woonplaats? Geef alleen de plaatsnaam.", "home_town", True),
    ("Waar wonen we?", "home_town", False),
    ("In welke plaats wonen wij", "home_town", False),
    ("Weet je in welk dorp we wonen? Alleen de plaatsnaam.", "home_town", True),
    ("HÉ EVA,  waar\twonen WIJ?", "home_town", False),
    ("Waar woon ik?", "my_town", False),
    ("Wat is mijn woonplaats?", "my_town", False),
    ("In welke stad woon ik, graag alleen de plaatsnaam", "my_town", True),
    ("Eva, kun je me vertellen waar ik woon?", "my_town", False),
    ("Weet jij wat mijn woonplaats is?\nAntwoord alleen met de plaatsnaam.", "my_town", True),
    ("Hoe heet ik?", "my_name", False),
    ("Wat is mijn naam? Noem alleen mijn naam.", "my_name", True),
    ("Weet je hoe ik heet?", "my_name", False),
    ("Hoe heet je?", "assistant_name", False),
    ("Hoi Eva, hoe heet jij?", "assistant_name", False),
    ("Wat is je naam? Alleen de naam.", "assistant_name", True),
    ("Wat is jouw naam? Geef uitsluitend je naam.", "assistant_name", True),
    ("Welke gezinsleden?", "residents", False),
    ("Wie horen bij ons gezin?", "residents", False),
    ("Wie behoort er allemaal tot mijn huishouden?", "residents", False),
    ("Wie zijn de leden van ons gezin?", "residents", False),
    ("Wie zitten er in ons gezin? Alleen namen.", "residents", True),
    ("Welke gezinsleden hebben we? Geef alleen de namen.", "residents", True),
])
def test_one_complete_question(text, key, only):
    assert native_text().resident_fact(text) == (key, only)


@pytest.mark.parametrize("text", [
    "", "Woonplaats", "Onze woonplaats wijzigen", "/woonplaats",
    "Waar ben ik?", "In welke plaats zijn we?", "Waar wonen we precies?",
    "Wat is het adres van ons huis?", "Toon mijn GPS-locatie", "Hoe heet onze straat?",
    "Waar woon jij?", "Waar woont mijn zus?", "Wat is de woonplaats van Kim?",
    "Wie is er thuis?", "Welke gezinsleden zijn nu thuis?", "Welke gezinsleden zijn er niet?",
    "Wie horen bij het gezin van mijn broer?", "Wie ben ik?", "Wie ben jij?",
    "Wat is zijn naam?", "Hoe heet je moeder?", "Wie mag er bij ons gezin?",
    "En waar wonen we?", "En mijn naam?", "Alleen de namen graag", "Waar dan?",
    "Hoe heet ik en waar woon ik?", "Wat is mijn naam? Wat is jouw naam?",
    "Wat is onze woonplaats? Geef alleen de plaatsnaam. En het weer?",
    "Waar woon ik? Alleen de namen.", "Hoe heet ik? Geef alleen je naam.",
    "Waar? Woon ik?", "Wat is mijn naam? Stuur die naar Kim.",
    "Onthoud mijn naam", "Zeg tegen Kim: waar wonen we?", "‘Waar wonen we?’",
    "Wat is onze woonplaats?" + " " * 200 + "Pas die aan.",
])
def test_contextual_or_additional_requests_stay_out_of_the_local_route(text):
    assert native_text().resident_fact(text) is None
