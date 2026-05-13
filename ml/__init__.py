"""ML scorer pipeline for the HL quant bot.

Submodules:
    build_features  - load Postgres warehouse → per-(coin, ts) feature matrix
    build_labels    - add forward 4-bar return label + sample weights
    train_xgb       - walk-forward train + gate evaluation
"""
