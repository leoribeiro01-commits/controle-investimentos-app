import streamlit as st

st.set_page_config(page_title="Meu Novo App", layout="wide")

st.title("Meu Novo App")
st.write("Projeto conectado ao GitHub e rodando no Streamlit!")

if st.button("Testar"):
    st.success("Tudo certo!")
