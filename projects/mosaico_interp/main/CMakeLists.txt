idf_component_register(SRCS "main.c"
    PRIV_REQUIRES app_audio app_config app_display app_network app_opus app_session app_transport app_ui esp_iris
        esp_mosaico_app_recovery esp_mosaico_gsp_bundle esp_mosaico_gsp_iris esp_lcd_touch
        mbedtls nvs_flash log)
