idf_component_register(SRCS "app_audio.c"
    INCLUDE_DIRS "include"
    REQUIRES esp-mosaico-bsp espressif__esp_codec_dev esp_driver_i2s)
