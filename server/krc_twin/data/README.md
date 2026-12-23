# Wear experiment data

`mead_friction.csv.gz` holds the extra friction torque (Nm) of each joint in every usable recording of a real robot's wear experiment, compared with a model of the healthy robot. `mead_friction.json` holds that model and the source.

These files are adapted from **ME-AD**, Mitsubishi Electric Research Laboratories (MERL), <https://doi.org/10.5281/zenodo.20817530>, licensed under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).

Changes: the original motion and torque recordings were filtered and reduced to one friction value per joint and recording by `server/tools/build_mead_friction.py`. The original recordings are not included.

**These two files are licensed under CC BY-SA 4.0**, not under the MIT licence of the rest of the project. MERL does not endorse this project.
