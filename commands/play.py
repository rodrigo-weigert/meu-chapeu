Play = {"name": "play",
        "description": "Stream some audio",
        "integration_types": [0],  # GUILD
        "contexts": [0],           # GUILD
        "options": [{"type": 3,    # STRING
                     "name": "query",
                     "description": "YouTube search terms or a public link to a single track",
                     "required": True,
                     "autocomplete": False}]}
