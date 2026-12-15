

def test_procedure_words_keep_account_questions_in_docs():
    from app.nodes.route import RouteResult
    from app.policy import decide

    acces = RouteResult(intent="acces")
    for q in ["Dois-je déverrouiller mon compte ENGIE ?", "je vois pas mes ventes sur le CRM",
              "J'ai oublié mon mot de passe", "Mon accès à la formation me permet-il de vendre ?"]:
        assert decide(acces, q, "salesman").target == "docs_skill", q
    for q in ["Je n'arrive plus à saisir de vente sur ma tablette, pourquoi ?",
              "Je n'arrive plus à me connecter à Swapp, c'est normal ?", "Suis-je encore actif ?"]:
        assert decide(acces, q, "salesman").target == "acces_skill", q
